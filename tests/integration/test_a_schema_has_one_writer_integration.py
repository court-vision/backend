"""The name of a schema says who writes it, and Postgres refuses the rest (migration 0102, cv_core/service_role.py)."""

import os
from pathlib import Path

import psycopg2
import pytest
from cv_core.service_role import as_role

from db import base
from db.base import db
from db.migrate import MIGRATIONS_DIR, apply_migrations

pytestmark = pytest.mark.integration

THE_LEAGUE_S = ("league_copies", "league_copy_days", "league_readers", "lineup_snapshots", "lineup_snapshot_players", "move_outcomes",
                "daily_matchup_scores")


def as_the_service(sql: str, role: str = "backend") -> list[tuple]:
    """Sends it on a connection in the service's role."""
    connection = psycopg2.connect(os.environ["DATABASE_URL"], options=as_role(role))
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        return cursor.fetchall() if cursor.description else []
    finally:
        connection.close()      # nothing it wrote is kept


def as_the_owner(sql: str) -> list[tuple]:
    return db.execute_sql(sql).fetchall()


@pytest.mark.parametrize("sql", [
    "INSERT INTO nba.players (id, name, name_normalized) VALUES (1641705, 'Victor Wembanyama', 'victor wembanyama')",
    "DELETE FROM nfl.players",
    "DELETE FROM mlb.projections",
    "DELETE FROM league.lineup_snapshots",
    "UPDATE league.league_copies SET version = 0",
    "DELETE FROM ops.metric_points",
    "CREATE TABLE usr.of_our_own (id int)",
])
def test_a_write_to_another_service_s_tables_is_refused(sql):
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        as_the_service(sql)


def test_the_service_s_own_connection_is_in_its_role():
    cursor = db.cursor()
    cursor.execute("SELECT current_user")
    assert cursor.fetchone() == ("backend",)


def test_a_build_that_cant_take_its_role_doesnt_start(monkeypatch):
    monkeypatch.setattr(base, "OPTIONS", as_role("nobody_made_this_role"))
    with pytest.raises(psycopg2.OperationalError, match="nobody_made_this_role"):
        apply_migrations(os.environ["DATABASE_URL"])


def test_it_writes_its_own_and_reads_the_others():
    as_the_service("DELETE FROM usr.team_holds WHERE false")
    for table in ("nba.players", "league.move_outcomes"):
        as_the_service(f"SELECT * FROM {table} LIMIT 1")


def test_only_moxie_reads_what_we_measure():
    """Tomorrow's table of points and one made later by hand among them: neither has a grant that anybody wrote."""
    as_the_owner("SELECT ops.metric_points_day(current_date + 1)")
    db.execute_sql("CREATE TABLE ops.made_later (id int)")
    try:
        assert as_the_owner("""
            SELECT role, relname FROM pg_class, unnest(ARRAY['backend', 'data_platform', 'features']) role
            WHERE relnamespace = 'ops'::regnamespace AND relkind IN ('r', 'p', 'v', 'm')
              AND has_table_privilege(role, pg_class.oid, 'SELECT, INSERT, UPDATE, DELETE')""") == []
    finally:
        db.execute_sql("DROP TABLE ops.made_later")
    for role in ("backend", "data_platform"):
        for table in ("metrics", "metric_points", "metric_days", "alerts"):
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                as_the_service(f"SELECT * FROM ops.{table} LIMIT 1", role)


def test_the_way_back_lets_them_read_it_again(integration_db):
    migrations = Path(MIGRATIONS_DIR)
    db.execute_sql((migrations / "0122__only_moxie_reads_what_we_measure.rollback.sql").read_text())
    try:
        for role in ("backend", "data_platform"):
            as_the_service("SELECT * FROM ops.metric_days LIMIT 1", role)
    finally:
        db.execute_sql((migrations / "0122__only_moxie_reads_what_we_measure.sql").read_text())


def test_the_facts_about_leagues_stand_together():
    assert {name for name, in as_the_owner("SELECT tablename FROM pg_tables WHERE schemaname = 'league'")} == set(THE_LEAGUE_S)


def test_features_reads_every_sport_s_facts():
    assert as_the_owner("SELECT relname FROM pg_class WHERE relnamespace IN ('nfl'::regnamespace, 'mlb'::regnamespace) AND relkind = 'r' "
                        "AND NOT has_table_privilege('features', oid, 'SELECT')") == []


def test_every_table_has_its_one_writer():
    """In every schema there is, so a new one without its grants fails here by itself, and so does a table made in another
    way than by a migration. `ops` is moxie's, `stats_s2` holds old names, and `public` is yoyo's."""
    writers = as_the_owner("""
        SELECT schemaname || '.' || tablename, schemaname = 'usr',
               string_agg(role, ', ') FILTER (WHERE has_table_privilege(role, format('%%I.%%I', schemaname, tablename), 'INSERT'))
        FROM pg_tables, unnest(ARRAY['backend', 'data_platform', 'features']) role
        WHERE schemaname NOT IN ('ops', 'stats_s2', 'public', 'information_schema') AND schemaname NOT LIKE 'pg\\_%%'
          AND tablename <> 'notification_log'
        GROUP BY schemaname, tablename""")
    assert {table.split(".")[0] for table, *_ in writers} >= {"nba", "nfl", "mlb", "league", "usr"}
    assert [(table, who) for table, of_users, who in writers if who != ("backend" if of_users else "data_platform")] == []


def test_what_features_may_do():
    assert as_the_owner("SELECT has_schema_privilege('features', 'usr', 'USAGE'), has_schema_privilege('features', 'league', 'USAGE'), "
                        "has_table_privilege('features', 'nba.players', 'SELECT')") == [(False, False, True)]


def test_the_database_reads_only_what_says_how_much_its_machine_takes():
    (memory,), = as_the_service("SELECT ops.machine_file('/proc/meminfo')", "data_platform")
    assert memory.startswith("MemTotal:")
    assert as_the_service("SELECT ops.machine_file('/sys/fs/cgroup/no.such.file')", "data_platform") == [(None,)]
    for path in ("/etc/passwd", "/proc/self/environ", "/sys/fs/cgroup/../../../etc/passwd", "PG_VERSION"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="none of the files"):
            as_the_service(f"SELECT ops.machine_file('{path}')", "data_platform")
    for role in ("backend", "features"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="permission denied for schema ops"):
            as_the_service("SELECT ops.machine_file('/proc/meminfo')", role)
