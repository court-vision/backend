"""
Integration: migration 0095 (the event bus deleted, step 6 of Backboard row `restate-flows`) against the real
schema: no trigger, function or table of it is left and nothing else in `ops` went, and its rollback puts back
what a gofer or data-platform build from before it names itself.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR

pytestmark = [pytest.mark.integration]

FORWARD = (Path(MIGRATIONS_DIR) / "0095__delete_the_event_bus.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0095__delete_the_event_bus.rollback.sql").read_text()
KEPT: set[str] = set()      # the tables that were here beside the bus and the metrics went in 0098
BUS = {"events", "events_handled", "event_answers"}


def rows(sql, args=()):
    return [tuple(r) for r in db.execute_sql(sql, args).fetchall()]


def tables():
    """What `ops` holds beside the metrics (migration 0089), whose points have a table a day."""
    return {t for (t,) in rows("SELECT tablename FROM pg_tables WHERE schemaname = 'ops'"
                               " AND tablename !~ '^metric' AND tablename <> 'alerts'")}


def functions():
    """But for the one that reads the machine's files (0105), which has nothing to do with the bus."""
    return {f for (f,) in rows("SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
                               " WHERE n.nspname = 'ops' AND p.proname <> 'machine_file' AND p.proname !~ '^metric'")}


def triggers():
    """Those whose function is in `ops`, and any left on a table of ours."""
    return rows("SELECT t.tgrelid::regclass::text, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE NOT t.tgisinternal AND n.nspname IN ('nba', 'usr', 'ops')")


def test_nothing_of_the_bus_is_left_and_the_other_ops_tables_are(integration_db):
    assert (tables(), functions(), triggers()) == (KEPT, set(), [])
    # No function elsewhere names it either
    assert rows("SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
                " WHERE n.nspname IN ('nba', 'usr')"
                " AND p.prosrc ~ 'ops\\.(events|event_answers|emit_|cancel_due|dime_hears)'") == []


def test_the_rollback_gives_older_builds_an_empty_bus_that_works_and_forward_takes_it_away_again(integration_db):
    due = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
    try:
        for _ in range(2):      # safe to run again
            db.execute_sql(ROLLBACK)
        assert tables() == KEPT | BUS and functions() == {"emit_event", "emit_due", "cancel_due"} and triggers() == []
        event = rows("SELECT ops.emit_event('schedule.changed', '{\"dates\": [\"2026-12-25\"]}')")[0][0]
        for at in (due, due + timedelta(hours=1)):                    # a second time for the same keys replaces it
            db.execute_sql("SELECT ops.emit_due('playoffs.due', '{}', %s)", (at,))
        assert rows("SELECT kind, keys, due_at FROM ops.events ORDER BY id") == [
            ("schedule.changed", {"dates": ["2026-12-25"]}, None), ("playoffs.due", {}, due + timedelta(hours=1))]
        db.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, 'schedule')", (event,))
        db.execute_sql("INSERT INTO ops.event_answers (event_id, job, item) VALUES (%s, 'late-scratch', 'x')", (event,))
        assert rows("SELECT ops.cancel_due('playoffs.due', '{}')") == [(1,)]
    finally:
        for _ in range(2):
            db.execute_sql(FORWARD)
    assert (tables(), functions(), triggers()) == (KEPT, set(), [])
    assert rows("SHOW lock_timeout") == [("0",)]                      # what the file sets, it puts back
