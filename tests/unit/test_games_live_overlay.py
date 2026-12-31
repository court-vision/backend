"""
Where today's slate (GET /v1/games/{today}) gets each game's live score, status,
period and clock: the live pipeline's newest snapshot of the game, which is its
live box score within the last few seconds.

Nothing here touches the database: the stored games and their snapshots are
handed in. The query behind the snapshots is
tests/integration/test_games_live_overlay_integration.py.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest
from freezegun import freeze_time

from cv_core.db.models.nba.live_game_score_snapshots import LatestSnapshot
from schemas.common import ApiStatus
from services.nba import games_service
from services.nba.games_service import GamesService, live_fields

pytestmark = pytest.mark.unit

TODAY = date(2026, 11, 10)
NOW = datetime(2026, 11, 11, 1, 30, 0)      # 8:30 PM ET, UTC and naive like `captured_at`
KNICKS, LAKERS, SUNS = "0022600151", "0022600152", "0022600153"


def stored(game_id: str, home: str = "NYK", away: str = "BOS", tip: str | None = "19:30") -> dict:
    """A game as nba.games has it before the post-game run: scheduled, no score."""
    return {
        "game_id": game_id, "game_date": TODAY.isoformat(), "home_team": home, "away_team": away,
        "home_score": None, "away_score": None, "status": "scheduled", "arena": "Madison Square Garden",
        "period": None, "game_clock": None, "start_time_et": tip,
    }


def snapshot(status=2, period=2, clock="PT04M41.00S", home=49, away=51, age=20) -> LatestSnapshot:
    return LatestSnapshot(status, period, clock, home, away, NOW - timedelta(seconds=age))


# ---------------------------------------------------------------------------
# live_fields
# ---------------------------------------------------------------------------


def test_the_snapshot_is_the_games_live_state() -> None:
    assert live_fields(stored(KNICKS), snapshot()) == {
        "home_score": 49, "away_score": 51, "status": "in_progress", "period": 2, "game_clock": "PT04M41.00S",
    }


def test_a_final_keeps_its_period_for_overtime() -> None:
    """The slate prints "Final/OT" off the period. A clock is for a game that is on."""
    final = live_fields(stored(KNICKS), snapshot(status=3, period=5, clock="PT00M00.00S", home=121, away=118))
    assert (final["status"], final["period"], final["game_clock"]) == ("final", 5, None)


def test_with_no_word_on_a_game_the_stored_row_is_left_alone() -> None:
    assert live_fields(stored(KNICKS), None) == {}


def test_a_stored_final_stands_against_an_unfinished_word() -> None:
    """The pipeline stopped mid-game and the game log has since closed the game: the slate must not reopen it."""
    final = {**stored(KNICKS), "status": "final", "home_score": 110, "away_score": 106}
    stalled = snapshot(period=3, home=80, away=77, age=7200)

    assert live_fields(final, stalled) == {}
    # A final word still overlays it: its period is what prints "Final/OT".
    closed = live_fields(final, snapshot(status=3, period=5, clock=None, home=110, away=106))
    assert (closed["status"], closed["period"], closed["home_score"]) == ("final", 5, 110)


# ---------------------------------------------------------------------------
# GET /v1/games/{date}, through the service
# ---------------------------------------------------------------------------


class Slate:
    """GamesService.get_games_on_date over handed-in games and snapshots."""

    def __init__(self, monkeypatch):
        self.games: list[dict] = []
        self.snapshots: dict[str, LatestSnapshot] = {}
        self.db_reads: list[str] = []
        self.live_age_ms: int | None = None

        async def run_db(name, fn, *args):
            self.db_reads.append(fn.__name__)
            if fn.__name__ == "_stored_today":
                return self.games, self.snapshots
            return self.games

        monkeypatch.setattr(games_service, "run_db", run_db)
        monkeypatch.setattr(games_service, "_get_nba_today", lambda: TODAY)

    def get(self, day: date = TODAY):
        with freeze_time(NOW):
            resp = asyncio.run(GamesService.get_games_on_date(day))
        assert resp.status == ApiStatus.SUCCESS
        self.live_age_ms = resp.data.live_age_ms
        return {game.game_id: game for game in resp.data.games}


@pytest.fixture
def slate(monkeypatch) -> Slate:
    return Slate(monkeypatch)


def test_todays_slate_is_the_pipelines_snapshots(slate) -> None:
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX"), stored(SUNS, "DEN", "UTA")]
    slate.snapshots = {
        KNICKS: snapshot(),
        LAKERS: snapshot(status=3, period=4, clock=None, home=110, away=106, age=3600),
        SUNS: snapshot(status=1, period=None, clock=None, home=0, away=0),
    }

    games = slate.get()

    assert slate.db_reads == ["_stored_today"]
    live = games[KNICKS]
    assert (live.status, live.period, live.game_clock, live.home_score, live.away_score) == (
        "in_progress", 2, "PT04M41.00S", 49, 51)
    assert (games[LAKERS].status, games[LAKERS].home_score, games[LAKERS].period) == ("final", 110, 4)
    assert (games[SUNS].status, games[SUNS].period, games[SUNS].game_clock) == ("scheduled", None, None)
    # What the snapshot does not carry is still the stored game's.
    assert (live.arena, live.start_time_et, live.home_team) == ("Madison Square Garden", "19:30", "NYK")


def test_a_game_with_no_snapshot_is_as_stored(slate) -> None:
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX", tip="22:30")]
    slate.snapshots = {KNICKS: snapshot()}

    games = slate.get()

    assert (games[KNICKS].status, games[KNICKS].home_score) == ("in_progress", 49)
    assert (games[LAKERS].status, games[LAKERS].home_score, games[LAKERS].start_time_et) == ("scheduled", None, "22:30")


def test_with_the_live_pipeline_stopped_a_game_stands_where_it_was_last_read(slate) -> None:
    """Nobody else is asked: the data platform is the only reader of the NBA. Its age says how old the word is."""
    slate.games = [stored(KNICKS)]
    slate.snapshots = {KNICKS: snapshot(age=900)}

    game = slate.get()[KNICKS]

    assert (game.status, game.period, game.home_score, game.game_clock) == ("in_progress", 2, 49, "PT04M41.00S")
    assert slate.live_age_ms == 900_000


def test_a_game_the_log_has_closed_is_not_reopened_by_a_stalled_snapshot(slate) -> None:
    slate.games = [{**stored(KNICKS), "status": "final", "home_score": 110, "away_score": 106}]
    slate.snapshots = {KNICKS: snapshot(period=3, home=80, away=77, age=7200)}

    game = slate.get()[KNICKS]

    assert (game.status, game.home_score, game.away_score, game.period) == ("final", 110, 106, None)


def test_another_date_is_the_stored_games_with_no_overlay_and_no_snapshot_read(slate) -> None:
    slate.games = [{**stored(KNICKS), "status": "final", "home_score": 110, "away_score": 106}]
    slate.snapshots = {KNICKS: snapshot()}

    games = slate.get(TODAY - timedelta(days=1))

    assert slate.db_reads == ["_stored_games"]
    assert (games[KNICKS].status, games[KNICKS].home_score, games[KNICKS].period) == ("final", 110, None)


def test_todays_slate_says_how_old_its_newest_snapshot_is(slate) -> None:
    """What a screen times its next read by (core/live_age.py): a night's games are
    snapshotted on the same run, and a final no longer read does not hold the age back."""
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX"), stored(SUNS, "DEN", "UTA")]
    slate.snapshots = {
        KNICKS: snapshot(age=1.5),
        LAKERS: snapshot(status=3, period=4, clock=None, home=110, away=106, age=3600),
        SUNS: snapshot(status=1, period=None, clock=None, home=0, away=0, age=1.2),
    }

    slate.get()

    assert slate.live_age_ms == 1200


def test_a_slate_with_no_snapshot_has_no_age(slate) -> None:
    slate.games = [stored(KNICKS)]

    slate.get()
    assert slate.live_age_ms is None

    slate.snapshots = {KNICKS: snapshot()}
    slate.get(TODAY - timedelta(days=1))                              # another date reads no snapshot
    assert slate.live_age_ms is None
