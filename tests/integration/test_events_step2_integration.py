"""
Migration 0067 against Postgres: news.stored and boards.stored, ops.event_answers, and a writer that
records its own event (the availability run's verdict.reaction) through ops.emit_event. Migration
0071: the analyst's own board writes record none. Migration 0075 dropped news.stored (its readers
take dime.news and news.to_read; tests/integration/test_events_only_when_due_integration.py).
"""

from datetime import date
from pathlib import Path

import pytest

from db.migrate import MIGRATIONS_DIR
from services import event_jobs

pytestmark = pytest.mark.integration

QUIET = (Path(MIGRATIONS_DIR) / "0071__analyst_boards_quiet.sql").read_text()  # 0067's function, as 0071 left it
# What 0075 did to 0067's news.stored: gone (re-applying 0067 here brings it back)
NEWS_GONE = ("DROP TRIGGER IF EXISTS news_items_stored ON nba.news_items;"
             " DROP FUNCTION IF EXISTS ops.news_items_stored();")

P = 990011  # a test player, deleted after each test with what references them


@pytest.fixture
def bus(integration_db):
    db = integration_db

    def clear():
        db.execute_sql("DELETE FROM nba.news_items WHERE source = 'test_feed'")
        db.execute_sql("DELETE FROM nba.daily_rankings WHERE player_id = %s", (P,))
        db.execute_sql("DELETE FROM nba.players WHERE id = %s", (P,))
        db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")

    # Other files roll migrations back and forward again: put this one's triggers back (idempotent).
    db.execute_sql((Path(MIGRATIONS_DIR) / "0066__ops_events.sql").read_text())
    db.execute_sql((Path(MIGRATIONS_DIR) / "0067__news_and_boards_events.sql").read_text())
    db.execute_sql(QUIET)
    db.execute_sql((Path(MIGRATIONS_DIR) / "0072__batch_finished_not_an_event.sql").read_text())  # 0066's batch trigger stays gone
    db.execute_sql(NEWS_GONE)
    clear()
    db.execute_sql(
        "INSERT INTO nba.players (id, name, name_normalized, created_at, updated_at)"
        " VALUES (%s, 'Test Wemby', 'test wemby', now(), now())",
        (P,),
    )
    yield db
    clear()


def _events(db) -> list[tuple[str, dict]]:
    return [(kind, keys) for kind, keys in db.execute_sql("SELECT kind, keys FROM ops.events ORDER BY id")]


def _item(db, source_item_id: str) -> int:
    """The news feed's insert: once per (source, source item id), a repeat skipped by the insert."""
    row = db.execute_sql(
        "INSERT INTO nba.news_items (source, source_item_id, headline, kind) VALUES ('test_feed', %s, 'x', 'injury')"
        " ON CONFLICT (source, source_item_id) DO NOTHING RETURNING id",
        (source_item_id,),
    ).fetchone()
    return row[0] if row else 0


def test_a_stored_news_item_is_no_event_of_its_own_since_0075(bus):
    # Its readers take dime.news (from the item's player links) and news.to_read (the feed's own)
    with bus.atomic():
        _item(bus, "a")
        _item(bus, "b")

    assert _events(bus) == []


def test_a_board_stored_in_batches_is_one_event(bus):
    insert = ("INSERT INTO nba.daily_rankings (as_of_date, season, source, board, player_id, rank)"
              " VALUES (%s, '2026-27', %s, %s, %s, 1)")
    with bus.atomic():
        bus.execute_sql(insert, (date(2026, 12, 10), "cv", "points", P))
        bus.execute_sql(insert, (date(2026, 12, 10), "cv", "categories", P))
    assert _events(bus) == [("boards.stored", {"dates": ["2026-12-10"], "sources": ["cv"]})]

    # A forced rebuild replaces the day's rows: an event too
    bus.execute_sql("UPDATE nba.daily_rankings SET rank = 2 WHERE player_id = %s AND source = 'cv'", (P,))
    assert _events(bus)[1:] == [("boards.stored", {"dates": ["2026-12-10"], "sources": ["cv"]})]


INSERT = ("INSERT INTO nba.daily_rankings (as_of_date, season, source, board, player_id, rank)"
          " VALUES (%s, '2026-27', %s, 'points', %s, 1)")


def test_the_analysts_own_boards_record_no_event(bus):
    """0071: the analyst stores its boards under `cv` (the morning build's source) and `cv_plain`
    with cv.board_writer set for its transaction: nothing for the analyst job to start again on."""
    with bus.atomic():
        bus.execute_sql("SET LOCAL cv.board_writer = 'analyst'")
        bus.execute_sql(INSERT, (date(2026, 12, 10), "cv", P))
        bus.execute_sql(INSERT, (date(2026, 12, 10), "cv_plain", P))
        bus.execute_sql("UPDATE nba.daily_rankings SET rank = 2 WHERE player_id = %s", (P,))
    assert _events(bus) == []

    # The setting ended with that transaction: the next write on the same connection is the morning build's
    bus.execute_sql(INSERT, (date(2026, 12, 11), "cv", P))
    assert _events(bus) == [("boards.stored", {"dates": ["2026-12-11"], "sources": ["cv"]})]


def test_another_writer_name_still_records(bus):
    with bus.atomic():
        bus.execute_sql("SET LOCAL cv.board_writer = 'daily_rankings'")
        bus.execute_sql(INSERT, (date(2026, 12, 10), "cv", P))
    assert _events(bus) == [("boards.stored", {"dates": ["2026-12-10"], "sources": ["cv"]})]


def test_0071_rollback_records_the_analysts_boards_again(bus):
    rollback = (Path(MIGRATIONS_DIR) / "0071__analyst_boards_quiet.rollback.sql").read_text()
    try:
        bus.execute_sql(rollback)
        with bus.atomic():
            bus.execute_sql("SET LOCAL cv.board_writer = 'analyst'")
            bus.execute_sql(INSERT, (date(2026, 12, 10), "cv", P))
        assert [kind for kind, _ in _events(bus)] == ["boards.stored"]
    finally:
        bus.execute_sql(QUIET)
    with bus.atomic():
        bus.execute_sql("SET LOCAL cv.board_writer = 'analyst'")
        bus.execute_sql(INSERT, (date(2026, 12, 12), "cv", P))
    assert len(_events(bus)) == 1


def test_a_role_without_ops_access_can_record_its_own_event(bus):
    """The availability run records verdict.reaction itself; whatever role it runs as can look the
    function up (USAGE on ops for every role), and still can't read the tables."""
    try:
        bus.execute_sql("DROP ROLE IF EXISTS cv_events_test_emitter")
        bus.execute_sql("CREATE ROLE cv_events_test_emitter")
    except Exception as exc:  # a test database whose user may not create roles
        pytest.skip(f"cannot create a role here: {exc}")
    try:
        with bus.atomic():
            bus.execute_sql("SET LOCAL ROLE cv_events_test_emitter")
            bus.execute_sql("SELECT ops.emit_event('verdict.reaction', %s::jsonb)", ('{"players": [1]}',))
            with pytest.raises(Exception):
                with bus.atomic():
                    bus.execute_sql("SELECT count(*) FROM ops.events")
        assert _events(bus) == [("verdict.reaction", {"players": [1]})]
    finally:
        bus.execute_sql("DROP ROLE IF EXISTS cv_events_test_emitter")


def test_an_item_is_claimed_once_per_event_and_job_and_goes_with_its_event(bus):
    event_id = bus.execute_sql("SELECT ops.emit_event('verdict.reaction', '{}'::jsonb)").fetchone()[0]
    item = f"{P}:2026-12-10"

    assert event_jobs.claim(event_id, item) == "claimed"
    assert event_jobs.claim(event_id, item) == "busy"     # still being answered: not counted answered
    event_jobs.release(event_id, item)                    # its answer raised: free to answer again
    assert event_jobs.claim(event_id, item) == "claimed"
    event_jobs.answered(event_id, item)
    assert event_jobs.claim(event_id, item) == "done"     # sent again after: already answered

    # A claim its process never answered is taken again once the lease has run out
    other = f"{P}:2026-12-11"
    assert event_jobs.claim(event_id, other) == "claimed"
    bus.execute_sql("UPDATE ops.event_answers SET claimed_at = now() - interval '16 minutes' WHERE item = %s",
                    (other,))
    assert event_jobs.claim(event_id, other) == "claimed"
    assert event_jobs.claim(event_id, other) == "busy"

    # Each team's answer to a change is its own row: a release of the change keeps them
    assert event_jobs.answered_teams(event_id, other) == frozenset()
    event_jobs.team_answered(event_id, other, 21)
    event_jobs.team_answered(event_id, other, 22)
    event_jobs.team_answered(event_id, other, 22)        # recorded twice: still one row
    event_jobs.team_answered(event_id, item, 23)          # another change's team
    event_jobs.release(event_id, other)
    assert event_jobs.answered_teams(event_id, other) == frozenset({21, 22})
    assert event_jobs.claim(event_id, other) == "claimed"

    bus.execute_sql("DELETE FROM ops.events WHERE id = %s", (event_id,))
    assert bus.execute_sql("SELECT count(*) FROM ops.event_answers").fetchone()[0] == 0


def test_0067_rollback_applies_and_the_forward_file_restores_it(bus):
    forward = (Path(MIGRATIONS_DIR) / "0067__news_and_boards_events.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0067__news_and_boards_events.rollback.sql").read_text()

    def triggers() -> set[str]:
        return {r[0] for r in bus.execute_sql(
            "SELECT tgname FROM pg_trigger WHERE tgname IN"
            " ('news_items_stored', 'daily_rankings_inserted', 'daily_rankings_updated')").fetchall()}

    try:
        bus.execute_sql(rollback)
        assert triggers() == set()
        assert bus.execute_sql("SELECT to_regclass('ops.event_answers')").fetchone()[0] is None
        _item(bus, "after-rollback")
        assert _events(bus) == []
    finally:
        bus.execute_sql(forward)
        bus.execute_sql(QUIET)  # the forward file is 0067's function; 0071 replaced it
    try:
        assert triggers() == {"news_items_stored", "daily_rankings_inserted", "daily_rankings_updated"}
        with bus.atomic():
            a = _item(bus, "restored")
            b = _item(bus, "restored-2")
        _item(bus, "restored")  # the next tick reads it again: skipped by the insert
        assert _events(bus) == [("news.stored", {"items": [a]}), ("news.stored", {"items": [b]})]
    finally:
        bus.execute_sql(NEWS_GONE)
