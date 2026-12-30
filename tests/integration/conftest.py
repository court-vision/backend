"""
Integration test fixtures.

Requires a running PostgreSQL instance.
Run with: TEST_MARKERS="integration" ./scripts/run_tests.sh

Uses a session-scoped fixture to build the schema from the real migration
chain once, then truncates mutable tables between each test for isolation.
"""

import os
from pathlib import Path

import pytest
from cv_core.service_role import owner_for_tests
from psycopg2 import OperationalError

from db.base import db
from db.migrate import MIGRATIONS_DIR, apply_migrations


@pytest.fixture(scope="session")
def integration_db():
    """
    Session-scoped: apply backend/migrations to the test DB and connect to it.

    The service's code works on it as in production, in the role that may write only its own tables. What a test itself
    sends may write any.

    Skips the entire session if the database is unavailable.
    """
    try:
        apply_migrations(os.environ["DATABASE_URL"])
    except OperationalError as exc:
        if os.environ.get("CI"):
            raise               # skipped, the whole run would be green without a test
        pytest.skip(f"Integration DB unavailable: {exc}")

    db.connect(reuse_if_open=True)
    with owner_for_tests(db, "backend", Path(__file__).parents[2], wrappers=("db/base.py", "core/tracing.py")):
        yield db

    if not db.is_closed():
        db.close()


@pytest.fixture(autouse=True)
def clean_tables(integration_db):
    """Truncate mutable tables between tests for isolation."""
    db.execute_sql("""
        TRUNCATE TABLE
            usr.stream_lane_events,
            usr.stream_lanes,
            usr.scheduled_pickups,
            league.lineup_snapshot_players,
            league.lineup_snapshots,
            usr.roster_moves,
            usr.late_scratches,
            usr.lineups,
            usr.teams,
            usr.leagues,
            usr.users,
            nba.player_availability,
            nba.availability_reports,
            nba.news_claims,
            nba.news_item_players,
            nba.news_item_teams,
            nba.news_items,
            nba.live_player_stats,
            nba.live_game_score_snapshots,
            nba.breakout_candidates,
            nba.player_injuries,
            nba.player_advanced_stats,
            nba.player_profiles,
            nba.player_ownership,
            nba.player_rolling_stats,
            nba.player_season_stats,
            nba.player_game_stats,
            nba.games,
            nba.player_history,
            nba.players
        RESTART IDENTITY CASCADE
    """)
    yield


@pytest.fixture
def event_bus(integration_db):
    """The event bus as migration 0095's rollback leaves it, and gone again after the test. A test that rolls
    back a migration from before 0095 needs it where that file, or one it runs again after, records events."""
    db.execute_sql((Path(MIGRATIONS_DIR) / "0095__delete_the_event_bus.rollback.sql").read_text())
    yield
    db.execute_sql((Path(MIGRATIONS_DIR) / "0095__delete_the_event_bus.sql").read_text())
