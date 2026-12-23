"""
Integration: migration 0069 (due events, the trigger runner's step 4) against the real schema: what
`ops.emit_due` and `ops.cancel_due` do for the kinds that still use them (Dime's check-ins, the pre-game
looks, the calendar jobs' own next looks), and its rollback.

The pickups' and stream lanes' due events, which 0069 also brought, went when both became durable flows
(migration 0080; tests/integration/test_flows_everywhere_integration.py).
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR

pytestmark = [pytest.mark.integration]

NOW = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)


def _sql(name):
    return (Path(MIGRATIONS_DIR) / f"{name}.sql").read_text()


@pytest.fixture(autouse=True)
def no_events(integration_db):
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    yield


def _emit(keys, due_at, kind="checkin.due"):
    return db.execute_sql("SELECT ops.emit_due(%s, %s::jsonb, %s)", (kind, json.dumps(keys), due_at)).fetchone()[0]


def _cancel(keys, kind="checkin.due"):
    return db.execute_sql("SELECT ops.cancel_due(%s, %s::jsonb)", (kind, json.dumps(keys))).fetchone()[0]


def _events():
    """(id, kind, keys, due_at) of every due event, oldest first."""
    return db.execute_sql("SELECT id, kind, keys, due_at FROM ops.events WHERE due_at IS NOT NULL ORDER BY id").fetchall()


def test_a_row_holds_one_due_event_at_its_newest_time():
    _emit({"teams": [21]}, NOW)
    other = _emit({"teams": [24]}, NOW)
    newest = _emit({"teams": [21]}, NOW + timedelta(hours=1))
    assert [(e[0], e[2], e[3]) for e in _events()] == [(other, {"teams": [24]}, NOW),
                                                       (newest, {"teams": [21]}, NOW + timedelta(hours=1))]


def test_a_cancelled_one_is_gone_and_a_handled_one_stays_as_the_record_of_its_run():
    handled = _emit({"teams": [21]}, NOW)
    db.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, 'dime-checkins')", (handled,))
    nxt = _emit({"teams": [21]}, NOW + timedelta(hours=1))
    assert [e[0] for e in _events()] == [handled, nxt]
    assert _cancel({"teams": [21]}) == 1 and _cancel({"teams": [21]}) == 0
    assert [e[0] for e in _events()] == [handled]


def test_0069_rollback_and_forward():
    _emit({"teams": [21]}, NOW)
    # As yoyo would: what came after it first. The pickups' trigger is 0077's version of 0069's.
    db.execute_sql(_sql("0080__asks_and_lanes_in_flows.rollback"))
    db.execute_sql(_sql("0069__due_events.rollback"))
    cols = {r[0] for r in db.execute_sql(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'ops' AND table_name = 'events'")}
    assert "due_at" not in cols and db.execute_sql("SELECT count(*) FROM ops.events").fetchone()[0] == 0
    for name in ("0069__due_events", "0077__pickups_in_flows", "0080__asks_and_lanes_in_flows"):
        db.execute_sql(_sql(name))
    _emit({"teams": [21]}, NOW)
    assert len(_events()) == 1
