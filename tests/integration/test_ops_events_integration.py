"""
Migration 0066 against Postgres: ops.events, ops.events_handled, the notify on cv_events, and the
pricing engine's input triggers. 0066's first trigger (a dispatched pipeline batch that finishes is
`<category>.finished`) is gone since 0072: the data platform records what happened itself.
"""

import json
import select
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2
import pytest

from db.migrate import MIGRATIONS_DIR

pytestmark = pytest.mark.integration


# Other files put 0066 back whole (its triggers on a table another file recreates), which brings
# back the batch trigger 0072 drops: drop it again after them (the file is idempotent).
DROP_BATCH_EVENTS = (Path(MIGRATIONS_DIR) / "0072__batch_finished_not_an_event.sql").read_text()


@pytest.fixture
def events(integration_db):
    integration_db.execute_sql(DROP_BATCH_EVENTS)
    integration_db.execute_sql("TRUNCATE ops.events, ops.events_handled, nba.pipeline_batches RESTART IDENTITY CASCADE")
    yield integration_db
    integration_db.execute_sql("TRUNCATE ops.events, ops.events_handled, nba.pipeline_batches RESTART IDENTITY CASCADE")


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


def test_a_finished_batch_is_no_longer_an_event(events):
    """0072: post-game looked every 15 minutes overnight and each look that re-dispatched a waiting
    pipeline was a batch, so post_game.finished fired all night. Opening, finishing, flagging and
    skipping a batch record nothing now."""
    batch = _open(events, "post_game", date(2026, 12, 8))
    _close(events, batch)
    events.execute_sql("UPDATE nba.pipeline_batches SET alerted = true WHERE id = %s", (batch,))
    pre = _open(events, "pre_game", date(2026, 12, 9))
    _close(events, pre)
    _open(events, "post_game", date(2026, 12, 9), decision="all_skipped")

    assert _events(events) == []
    assert events.execute_sql(
        "SELECT count(*) FROM pg_trigger WHERE tgname = 'pipeline_batches_finished'"
    ).fetchone()[0] == 0
    assert events.execute_sql(
        "SELECT to_regprocedure('ops.pipeline_batches_finished()') IS NULL"
    ).fetchone()[0]


def test_0072_rolls_back_to_the_batch_event(events):
    rollback = (Path(MIGRATIONS_DIR) / "0072__batch_finished_not_an_event.rollback.sql").read_text()
    events.execute_sql(rollback)
    try:
        batch = _open(events, "post_game", date(2026, 12, 8))
        _close(events, batch)
        assert _events(events) == [("post_game.finished", {"dates": ["2026-12-08"], "batches": [batch]})]
    finally:
        events.execute_sql(DROP_BATCH_EVENTS)


def test_the_event_is_notified_on_commit(events, monkeypatch):
    import os

    listener = psycopg2.connect(os.environ["DATABASE_URL"])
    listener.autocommit = True
    try:
        listener.cursor().execute("LISTEN cv_events")
        with events.atomic():  # the data platform's write: the event and its notify go with the commit
            events.execute_sql("SELECT ops.emit_event('game_logs.stored', '{\"dates\": [\"2026-12-08\"]}'::jsonb)")
            ready, _, _ = select.select([listener], [], [], 0.2)
            assert not ready, "notified before the commit"

        ready, _, _ = select.select([listener], [], [], 5)
        assert ready, "no notify within 5 s"
        listener.poll()
        [note] = listener.notifies
        payload = json.loads(note.payload)
        [(event_id,)] = events.execute_sql("SELECT id FROM ops.events")
        assert payload == {"id": event_id, "kind": "game_logs.stored"}
    finally:
        listener.close()


def test_handled_is_per_job_and_goes_with_the_event(events):
    event_id = events.execute_sql("SELECT ops.emit_event('game_logs.stored', '{\"dates\": []}'::jsonb)").fetchone()[0]
    events.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, 'daily-rankings'), (%s, 'engine')",
                       (event_id, event_id))
    with pytest.raises(Exception):
        with events.atomic():
            events.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, 'engine')", (event_id,))

    events.execute_sql("DELETE FROM ops.events WHERE id = %s", (event_id,))

    assert events.execute_sql("SELECT count(*) FROM ops.events_handled").fetchone()[0] == 0


# --- The pricing engine's inputs -------------------------------------------------------------

P1, P2 = 990001, 990002  # test players, deleted after each test with what references them


@pytest.fixture
def inputs(integration_db):
    db = integration_db

    def clear():
        db.execute_sql("DELETE FROM nba.games WHERE game_id LIKE 'T%%'")
        db.execute_sql("DELETE FROM nba.player_profiles WHERE player_id IN (%s, %s)", (P1, P2))
        db.execute_sql("DELETE FROM nba.players WHERE id IN (%s, %s)", (P1, P2))
        db.execute_sql("DELETE FROM nba.teams WHERE id IN ('ZZA', 'ZZB', 'ZZC')")
        db.execute_sql("TRUNCATE ops.events, ops.events_handled RESTART IDENTITY CASCADE")

    # Other files roll a migration back and forward again (0035 recreates nba.player_availability),
    # which drops this migration's triggers on that table: put them back (the file is idempotent).
    db.execute_sql((Path(MIGRATIONS_DIR) / "0066__ops_events.sql").read_text())
    db.execute_sql(DROP_BATCH_EVENTS)
    clear()
    for team in ("ZZA", "ZZB", "ZZC"):
        db.execute_sql(
            "INSERT INTO nba.teams (id, name, conference, division, created_at, updated_at)"
            " VALUES (%s, %s, 'West', 'Southwest', now(), now())",
            (team, f"Test {team}"),
        )
    for pid in (P1, P2):
        db.execute_sql(
            "INSERT INTO nba.players (id, name, name_normalized, created_at, updated_at)"
            " VALUES (%s, %s, %s, now(), now())",
            (pid, f"Test {pid}", f"test {pid}"),
        )
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    yield db
    clear()


def _verdict(db, pid: int, day: date, verdict: str, previous=None, expected_return=None, reason="x") -> None:
    """The availability job's write: an upsert of the whole row."""
    db.execute_sql(
        "INSERT INTO nba.player_availability (player_id, game_date, verdict, previous_verdict, expected_return,"
        " reason, changed_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, now(), now())"
        " ON CONFLICT (player_id, game_date) DO UPDATE SET verdict = EXCLUDED.verdict,"
        " previous_verdict = EXCLUDED.previous_verdict, expected_return = EXCLUDED.expected_return,"
        " reason = EXCLUDED.reason, updated_at = now()",
        (pid, day, verdict, previous, expected_return, reason),
    )


def test_a_verdict_is_an_event_only_when_it_changes(inputs):
    day = date(2026, 12, 9)
    _verdict(inputs, P1, day, "available")  # nothing listed him: not news
    _verdict(inputs, P2, day, "out", previous="out")  # out all week, the date's first row: not news
    assert _events(inputs) == []

    _verdict(inputs, P1, day, "available", reason="rewritten")  # the same verdict two minutes later
    assert _events(inputs) == []

    _verdict(inputs, P1, day, "questionable", previous="available")
    _verdict(inputs, P2, day, "out", previous="out", expected_return=date(2026, 12, 15))
    _verdict(inputs, P1, date(2026, 12, 10), "out", previous="questionable")  # a new date, a new verdict

    assert _events(inputs) == [
        ("verdict.changed", {"players": [P1], "dates": ["2026-12-09"]}),
        ("verdict.changed", {"players": [P2], "dates": ["2026-12-09"]}),
        ("verdict.changed", {"players": [P1], "dates": ["2026-12-10"]}),
    ]


def test_one_pass_of_verdicts_is_one_event(inputs):
    day = date(2026, 12, 9)
    inputs.execute_sql(
        "INSERT INTO nba.player_availability (player_id, game_date, verdict, previous_verdict)"
        " VALUES (%s, %s, 'out', NULL), (%s, %s, 'doubtful', NULL)",
        (P1, day, P2, day),
    )
    assert _events(inputs) == [("verdict.changed", {"players": [P1, P2], "dates": ["2026-12-09"]})]


def test_a_note_written_or_replaced_is_an_event(inputs):
    cur = inputs.execute_sql(
        "INSERT INTO nba.projection_adjustments (player_id, season, kind, scope, minutes, note, author, review_date)"
        " VALUES (%s, '2026-27', 'role', 'season', 32, 'starts while the starter is out', 'test', %s) RETURNING id",
        (P1, date(2026, 12, 12)),
    )
    note_id = cur.fetchone()[0]
    inputs.execute_sql("UPDATE nba.projection_adjustments SET retired_at = now() WHERE id = %s", (note_id,))

    assert _events(inputs) == [
        ("note.changed", {"players": [P1]}),
        ("note.changed", {"players": [P1]}),
    ]


def _game(db, game_id: str, day: date, home: str, away: str) -> None:
    db.execute_sql(
        "INSERT INTO nba.games (game_id, game_date, season, home_team_id, away_team_id, status, updated_at,"
        " start_time_et) VALUES (%s, %s, '2026-27', %s, %s, 'scheduled', now(), '19:30')",
        (game_id, day, home, away),
    )


def test_the_schedule_changes_but_scores_are_not_events(inputs):
    _game(inputs, "T001", date(2026, 12, 9), "ZZA", "ZZB")
    assert _events(inputs) == [
        ("schedule.changed", {"dates": ["2026-12-09"], "teams": ["ZZA", "ZZB"], "games": ["T001"]}),
    ]

    inputs.execute_sql(
        "UPDATE nba.games SET home_score = 54, away_score = 50, status = 'live', updated_at = now()"
        " WHERE game_id = 'T001'"
    )
    assert len(_events(inputs)) == 1  # a live score is not a schedule change

    inputs.execute_sql("UPDATE nba.games SET start_time_et = '20:00' WHERE game_id = 'T001'")
    inputs.execute_sql("UPDATE nba.games SET game_date = '2026-12-11' WHERE game_id = 'T001'")  # postponed
    inputs.execute_sql("DELETE FROM nba.games WHERE game_id = 'T001'")

    assert _events(inputs)[1:] == [
        ("schedule.changed", {"dates": ["2026-12-09"], "teams": ["ZZA", "ZZB"], "games": ["T001"]}),
        ("schedule.changed", {"dates": ["2026-12-09", "2026-12-11"], "teams": ["ZZA", "ZZB"], "games": ["T001"]}),
        ("schedule.changed", {"dates": ["2026-12-11"], "teams": ["ZZA", "ZZB"], "games": ["T001"]}),
    ]


def test_a_player_changing_teams_is_an_event(inputs):
    inputs.execute_sql(
        "INSERT INTO nba.player_profiles (player_id, team_id, updated_at) VALUES (%s, 'ZZA', now()), (%s, NULL, now())",
        (P1, P2),
    )
    inputs.execute_sql("UPDATE nba.player_profiles SET updated_at = now() WHERE player_id IN (%s, %s)", (P1, P2))
    inputs.execute_sql("UPDATE nba.player_profiles SET team_id = 'ZZC' WHERE player_id = %s", (P1,))

    assert _events(inputs) == [
        ("player_team.changed", {"players": [P1], "teams": ["ZZA"]}),
        ("player_team.changed", {"players": [P1], "teams": ["ZZA", "ZZC"]}),
    ]


def test_a_snapshot_stored_in_batches_is_one_event(inputs):
    """The data platform's live_projection.store: stale rows deleted, then batched upserts, in one
    transaction. Storing it again the same day (after a note) updates the rows: one more event."""
    run = str(uuid.uuid4())
    upsert = (
        "INSERT INTO nba.player_projections (player_id, season, source, as_of_date, min, pipeline_run_id)"
        " VALUES (%s, '2026-27', 'cv_live', '2026-12-09', 30, %s)"
        " ON CONFLICT (player_id, season, source, as_of_date) DO UPDATE SET min = EXCLUDED.min,"
        " pipeline_run_id = EXCLUDED.pipeline_run_id"
    )

    def store(run_id: str) -> None:
        with inputs.atomic():
            inputs.execute_sql(
                "DELETE FROM nba.player_projections WHERE source = 'cv_live' AND as_of_date = '2026-12-09'"
                " AND player_id NOT IN (%s, %s)",
                (P1, P2),
            )
            inputs.execute_sql(upsert, (P1, run_id))
            inputs.execute_sql(upsert, (P2, run_id))

    store(run)
    assert _events(inputs) == [
        ("projections.stored", {"sources": ["cv_live"], "dates": ["2026-12-09"], "runs": [run]}),
    ]

    again = str(uuid.uuid4())
    store(again)
    assert _events(inputs)[1:] == [
        ("projections.stored", {"sources": ["cv_live"], "dates": ["2026-12-09"], "runs": [again]}),
    ]


def test_a_writer_without_access_to_ops_still_writes_and_its_event_is_recorded(inputs):
    """The trigger runs inside the writer's statement: a role that may write the table but has no
    USAGE on schema ops must not have its write refused (Codex review on backend#203)."""
    try:
        inputs.execute_sql("DROP ROLE IF EXISTS cv_events_test_writer")
        inputs.execute_sql("CREATE ROLE cv_events_test_writer")
    except Exception as exc:  # a test database whose user may not create roles
        pytest.skip(f"cannot create a role here: {exc}")
    try:
        inputs.execute_sql("GRANT USAGE ON SCHEMA nba TO cv_events_test_writer")
        inputs.execute_sql("GRANT SELECT, INSERT ON nba.games TO cv_events_test_writer")
        with inputs.atomic():
            inputs.execute_sql("SET LOCAL ROLE cv_events_test_writer")
            with pytest.raises(Exception):  # it really can't read ops itself
                with inputs.atomic():
                    inputs.execute_sql("SELECT count(*) FROM ops.events")
            _game(inputs, "T002", date(2026, 12, 9), "ZZA", "ZZB")
        assert _events(inputs) == [
            ("schedule.changed", {"dates": ["2026-12-09"], "teams": ["ZZA", "ZZB"], "games": ["T002"]}),
        ]
    finally:
        inputs.execute_sql("REVOKE ALL ON nba.games FROM cv_events_test_writer")
        inputs.execute_sql("REVOKE ALL ON SCHEMA nba FROM cv_events_test_writer")
        inputs.execute_sql("DROP ROLE IF EXISTS cv_events_test_writer")
