"""
Migration 0066 against Postgres: ops.events, ops.events_handled and the first trigger (a dispatched
pipeline batch that finishes is one `<category>.finished` event, notified on cv_events).
"""

import json
import select
import uuid
from datetime import date, datetime, timezone

import psycopg2
import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def events(integration_db):
    integration_db.execute_sql("TRUNCATE ops.events, ops.events_handled, nba.pipeline_batches RESTART IDENTITY")
    yield integration_db
    integration_db.execute_sql("TRUNCATE ops.events, ops.events_handled, nba.pipeline_batches RESTART IDENTITY")


def _open(db, category: str, nba_date: date, decision: str = "dispatched") -> str:
    """A batch row as PipelineBatch.open writes it: dispatched ones are open, others already complete."""
    batch_id = str(uuid.uuid4())
    completed = None if decision == "dispatched" else datetime.now(timezone.utc)
    db.execute_sql(
        "INSERT INTO nba.pipeline_batches (id, category, nba_date, triggered_at, completed_at, decision, reason,"
        " forced, pipelines, alerted) VALUES (%s, %s, %s, now(), %s, %s, 'due', false, '{}'::jsonb, false)",
        (batch_id, category, nba_date, completed, decision),
    )
    return batch_id


def _close(db, batch_id: str) -> None:
    """PipelineBatch.close: the outcomes folded in and completed_at set, in one UPDATE."""
    db.execute_sql(
        "UPDATE nba.pipeline_batches SET completed_at = now(),"
        " pipelines = '{\"player_game_stats\": {\"status\": \"success\"}}'::jsonb WHERE id = %s",
        (batch_id,),
    )


def _events(db) -> list[tuple[str, dict]]:
    return [(kind, keys) for kind, keys in db.execute_sql("SELECT kind, keys FROM ops.events ORDER BY id")]


def test_a_finished_post_game_batch_is_one_event(events):
    batch = _open(events, "post_game", date(2026, 12, 8))
    assert _events(events) == []  # opening is not an event

    _close(events, batch)

    assert _events(events) == [("post_game.finished", {"dates": ["2026-12-08"], "batches": [batch]})]


def test_only_the_finish_is_an_event(events):
    batch = _open(events, "pre_game", date(2026, 12, 9))
    _close(events, batch)
    # A later write to the same row (the completeness alert's flag) is not a second finish
    events.execute_sql("UPDATE nba.pipeline_batches SET alerted = true WHERE id = %s", (batch,))

    assert [kind for kind, _ in _events(events)] == ["pre_game.finished"]


def test_skipped_batches_are_not_events(events):
    skipped = _open(events, "post_game", date(2026, 12, 8), decision="all_skipped")
    events.execute_sql("UPDATE nba.pipeline_batches SET alerted = true WHERE id = %s", (skipped,))

    assert _events(events) == []


def test_one_statement_is_one_event_per_category(events):
    a = _open(events, "post_game", date(2026, 12, 7))
    b = _open(events, "post_game", date(2026, 12, 8))
    events.execute_sql("UPDATE nba.pipeline_batches SET completed_at = now() WHERE id IN (%s, %s)", (a, b))

    [(kind, keys)] = _events(events)
    assert kind == "post_game.finished"
    assert keys["dates"] == ["2026-12-07", "2026-12-08"]
    assert sorted(keys["batches"]) == sorted([a, b])


def test_the_event_is_notified_on_commit(events, monkeypatch):
    import os

    listener = psycopg2.connect(os.environ["DATABASE_URL"])
    listener.autocommit = True
    try:
        listener.cursor().execute("LISTEN cv_events")
        batch = _open(events, "post_game", date(2026, 12, 8))
        _close(events, batch)

        ready, _, _ = select.select([listener], [], [], 5)
        assert ready, "no notify within 5 s"
        listener.poll()
        [note] = listener.notifies
        payload = json.loads(note.payload)
        [(event_id,)] = events.execute_sql("SELECT id FROM ops.events")
        assert payload == {"id": event_id, "kind": "post_game.finished"}
    finally:
        listener.close()


def test_handled_is_per_job_and_goes_with_the_event(events):
    event_id = events.execute_sql("SELECT ops.emit_event('post_game.finished', '{\"dates\": []}'::jsonb)").fetchone()[0]
    events.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, 'daily-rankings'), (%s, 'engine')",
                       (event_id, event_id))
    with pytest.raises(Exception):
        with events.atomic():
            events.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, 'engine')", (event_id,))

    events.execute_sql("DELETE FROM ops.events WHERE id = %s", (event_id,))

    assert events.execute_sql("SELECT count(*) FROM ops.events_handled").fetchone()[0] == 0
