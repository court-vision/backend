"""
A migration that meets a busy table (db/migrate.py LOCK_TIMEOUT): it gives up with nothing applied, instead
of holding up everybody who comes after it, and goes through on the next try.
"""

import os
import threading
import time

import psycopg2
import pytest

from db import migrate
from db.base import db

pytestmark = pytest.mark.integration

ID = "9999__a_test_column"
URL = os.environ.get("DATABASE_URL", "")


def _column() -> bool:
    return db.execute_sql(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'nba' AND table_name = 'pipeline_runs' "
        "AND column_name = 'a_test_column'").fetchone() is not None


@pytest.fixture
def migration(integration_db, monkeypatch, tmp_path):
    """One pending migration, which sets no limit of its own."""
    (tmp_path / f"{ID}.sql").write_text("ALTER TABLE nba.pipeline_runs ADD COLUMN a_test_column integer;")
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(migrate, "LOCK_TIMEOUT", "500ms")
    yield
    db.execute_sql("ALTER TABLE nba.pipeline_runs DROP COLUMN IF EXISTS a_test_column")
    db.execute_sql("DELETE FROM public._yoyo_migration WHERE migration_id = %s", (ID,))
    db.execute_sql("DELETE FROM public._yoyo_log WHERE migration_id = %s", (ID,))


def test_a_migration_gives_up_on_a_busy_table_and_goes_through_later(migration):
    writer = psycopg2.connect(URL)
    release = threading.Timer(20, writer.rollback)      # without the limit it would wait on the writer for good
    try:
        with writer.cursor() as cur:
            cur.execute("LOCK TABLE nba.pipeline_runs IN ROW EXCLUSIVE MODE")       # as an open write holds it
        release.start()
        started = time.monotonic()
        with pytest.raises(psycopg2.errors.LockNotAvailable):
            migrate.apply_migrations(URL)
        assert time.monotonic() - started < 10
        assert not _column()
    finally:
        release.cancel()
        writer.rollback()
        writer.close()
    assert migrate.apply_migrations(URL) == [ID]
    assert _column()


def test_the_limit_leaves_the_rest_of_the_url_alone():
    uri = migrate.parse_uri(migrate._with_lock_timeout(
        "postgresql://cv:p%40ss@db.internal:5432/court?sslmode=require&options=-c%20statement_timeout%3D9s"))
    assert (uri.username, uri.password, uri.hostname, uri.port, uri.database) == (
        "cv", "p@ss", "db.internal", 5432, "court")
    assert uri.args == {"sslmode": "require", "options": "-c statement_timeout=9s -c lock_timeout=5s"}


def _row(sql: str):
    return db.execute_sql(sql).fetchone()


def test_a_start_that_was_killed_holds_nobody_up(migration):
    db.execute_sql("INSERT INTO public.yoyo_lock (locked, ctime, pid) VALUES (1, now(), 12345)")     # what yoyo leaves then
    assert migrate.apply_migrations(URL) == [ID]
    assert _column() and _row("SELECT 1 FROM public.yoyo_lock") is None


def test_a_start_waits_for_the_one_before_it(migration, monkeypatch):
    monkeypatch.setattr(migrate, "START_LOCK_TIMEOUT", "300ms")
    db.execute_sql("INSERT INTO public.yoyo_lock (locked, ctime, pid) VALUES (1, now(), 12345)")
    other = psycopg2.connect(URL)
    try:
        with other.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s, %s)", migrate.START_LOCK)
        with pytest.raises(psycopg2.errors.LockNotAvailable):
            migrate.apply_migrations(URL)
        assert not _column() and _row("SELECT 1 FROM public.yoyo_lock") is not None       # the other's row is left alone
    finally:
        other.close()                               # its process is gone, and the lock with it
    assert migrate.apply_migrations(URL) == [ID]
