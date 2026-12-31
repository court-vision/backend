"""
Where today's slate (GET /v1/games/{today}) gets each game's live score, status,
period and clock.

They were read from the NBA's scoreboard file on every request, and that file
moves about once in ten minutes (the median gap between changes was 600 s in
every game of 2026-11-09): the slate still showed a tip time for minutes after
the tip and held each score for ten. They are now the live pipeline's newest
snapshot of the game, which is its live box score within the last few seconds.

The scoreboard is still asked when the snapshots cannot answer (none of a game
that should have begun, or one that has stopped moving for a game not final),
and then each game takes whichever of the two is further along.

Nothing here touches the database or the network: the stored games, their
snapshots and the scoreboard are handed in. The query behind the snapshots is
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
from services.nba.games_service import GamesService, SNAPSHOT_FRESH_SECONDS, live_fields, needs_scoreboard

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


def listed(game_id: str, status=2, period=1, clock="PT00M00.00S", home=28, away=25) -> dict:
    """The game's entry on the NBA scoreboard, as the extractor hands it over."""
    return {
        "game_id": game_id, "game_status": status, "period": period, "game_clock": clock,
        "home_team": "NYK", "away_team": "BOS", "home_score": home, "away_score": away,
    }


# ---------------------------------------------------------------------------
# needs_scoreboard
# ---------------------------------------------------------------------------


def test_fresh_snapshots_of_every_game_need_no_scoreboard() -> None:
    snapshots = {KNICKS: snapshot(), LAKERS: snapshot(status=1, period=None, clock=None, home=0, away=0)}
    assert not needs_scoreboard([stored(KNICKS), stored(LAKERS)], snapshots, NOW)


def test_a_game_with_no_snapshot_needs_the_scoreboard() -> None:
    """Before the pipeline's window opens (15 minutes ahead of the first tip) there are none at all."""
    assert needs_scoreboard([stored(KNICKS), stored(LAKERS)], {KNICKS: snapshot()}, NOW)
    assert needs_scoreboard([stored(KNICKS)], {}, NOW)
    assert not needs_scoreboard([], {}, NOW)


@pytest.mark.parametrize(("status", "age", "needed"), [
    (2, SNAPSHOT_FRESH_SECONDS, False),
    (2, SNAPSHOT_FRESH_SECONDS + 1, True),     # 36 reads without one: the pipeline is not running
    (1, SNAPSHOT_FRESH_SECONDS + 1, True),
    (3, 6 * 3600, False),                       # a final does not age: the game is no longer read
])
def test_a_snapshot_that_stopped_moving_needs_the_scoreboard_unless_the_game_is_final(status, age, needed) -> None:
    assert needs_scoreboard([stored(KNICKS)], {KNICKS: snapshot(status=status, age=age)}, NOW) is needed


@pytest.mark.parametrize(("tip", "needed"), [
    ("20:31", False),       # a minute from now
    ("20:30", True),        # now
    (None, True),           # no time set: it may have begun
])
def test_a_game_before_its_own_tip_needs_no_scoreboard(tip, needed) -> None:
    """The pipeline starts on each game half an hour before it, so a late game has no fresh snapshot all evening."""
    unread = snapshot(status=1, period=None, clock=None, home=0, away=0, age=3 * 3600)
    assert needs_scoreboard([stored(LAKERS, tip=tip)], {LAKERS: unread}, NOW) is needed
    assert needs_scoreboard([stored(LAKERS, tip=tip)], {}, NOW) is needed


def test_a_game_that_began_early_is_a_game_that_is_on() -> None:
    assert needs_scoreboard([stored(LAKERS, tip="21:00")], {LAKERS: snapshot(age=SNAPSHOT_FRESH_SECONDS + 1)}, NOW)


# ---------------------------------------------------------------------------
# live_fields
# ---------------------------------------------------------------------------


def test_the_snapshot_is_the_games_live_state() -> None:
    assert live_fields(stored(KNICKS), snapshot(), None) == {
        "home_score": 49, "away_score": 51, "status": "in_progress", "period": 2, "game_clock": "PT04M41.00S",
    }


def test_a_final_keeps_its_period_for_overtime() -> None:
    """The slate prints "Final/OT" off the period."""
    final = live_fields(stored(KNICKS), snapshot(status=3, period=5, clock=None, home=121, away=118), None)
    assert (final["status"], final["period"], final["game_clock"]) == ("final", 5, None)


def test_the_snapshot_stands_against_an_older_scoreboard() -> None:
    """The usual case when both are read: the scoreboard is the one minutes behind."""
    fields = live_fields(stored(KNICKS), snapshot(), listed(KNICKS))
    assert (fields["period"], fields["home_score"], fields["away_score"]) == (2, 49, 51)


@pytest.mark.parametrize("ahead", [
    dict(status=3, period=2, home=49, away=51),      # a later status
    dict(status=2, period=3, home=49, away=51),      # a later period
    dict(status=2, period=2, home=52, away=51),      # more points on the board
])
def test_a_scoreboard_further_along_than_a_stalled_snapshot_is_taken(ahead) -> None:
    fields = live_fields(stored(KNICKS), snapshot(age=900), listed(KNICKS, clock="PT09M00.00S", **ahead))
    assert (fields["status"], fields["period"], fields["home_score"]) == (
        {2: "in_progress", 3: "final"}[ahead["status"]], ahead["period"], ahead["home"],
    )
    assert fields["game_clock"] == "PT09M00.00S"


def test_level_with_a_stalled_snapshot_the_clock_says_which_is_the_later() -> None:
    """A stretch with no score: the same period and points, and only the clock has moved."""
    stalled = snapshot(period=4, clock="PT05M00.00S", home=101, away=99, age=900)
    level = dict(period=4, home=101, away=99)

    def clock(snap, board_clock):
        return live_fields(stored(KNICKS), snap, listed(KNICKS, clock=board_clock, **level))["game_clock"]

    assert clock(stalled, "PT01M00.00S") == "PT01M00.00S"
    assert clock(stalled, "PT07M30.00S") == "PT05M00.00S"
    assert clock(stalled, "PT05M00.00S") == "PT05M00.00S"
    # A clock that cannot be read settles nothing, whichever side lacks it: the snapshot stands.
    assert clock(stalled, "") == "PT05M00.00S"
    assert clock(snapshot(period=4, clock=None, home=101, away=99, age=900), "PT01M00.00S") is None


def test_with_no_snapshot_the_scoreboard_is_the_games_state_as_it_was() -> None:
    assert live_fields(stored(KNICKS), None, listed(KNICKS)) == {
        "home_score": 28, "away_score": 25, "status": "in_progress", "period": 1, "game_clock": "PT00M00.00S",
    }


def test_with_no_word_on_a_game_the_stored_row_is_left_alone() -> None:
    assert live_fields(stored(KNICKS), None, None) == {}


def test_a_stored_final_stands_against_an_unfinished_word() -> None:
    """The pipeline stopped mid-game and the game log has since closed the game: the slate must not reopen it."""
    final = {**stored(KNICKS), "status": "final", "home_score": 110, "away_score": 106}
    stalled = snapshot(period=3, home=80, away=77, age=7200)

    assert live_fields(final, stalled, None) == {}
    assert live_fields(final, stalled, listed(KNICKS, period=4, clock="PT02M00.00S", home=101, away=99)) == {}
    assert live_fields(final, None, listed(KNICKS)) == {}
    # A final word still overlays it: its period is what prints "Final/OT".
    closed = live_fields(final, snapshot(status=3, period=5, clock=None, home=110, away=106), None)
    assert (closed["status"], closed["period"], closed["home_score"]) == ("final", 5, 110)


# ---------------------------------------------------------------------------
# GET /v1/games/{date}, through the service
# ---------------------------------------------------------------------------


class Slate:
    """GamesService.get_games_on_date over handed-in games, snapshots and scoreboard."""

    def __init__(self, monkeypatch):
        self.games: list[dict] = []
        self.snapshots: dict[str, LatestSnapshot] = {}
        self.scoreboard: list[dict] | Exception = []
        self.scoreboard_reads = 0
        self.db_reads: list[str] = []
        self.live_age_ms: int | None = None

        async def run_db(name, fn, *args):
            self.db_reads.append(fn.__name__)
            if fn.__name__ == "_stored_today":
                return self.games, self.snapshots
            return self.games

        async def run_blocking_provider(provider, operation, fn, *args):
            assert (provider, operation) == ("nba", "games_scoreboard")
            self.scoreboard_reads += 1
            if isinstance(self.scoreboard, Exception):
                raise self.scoreboard
            return self.scoreboard

        monkeypatch.setattr(games_service, "run_db", run_db)
        monkeypatch.setattr(games_service, "run_blocking_provider", run_blocking_provider)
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


def test_todays_slate_is_the_pipelines_snapshots_and_asks_the_nba_nothing(slate) -> None:
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX"), stored(SUNS, "DEN", "UTA")]
    slate.snapshots = {
        KNICKS: snapshot(),
        LAKERS: snapshot(status=3, period=4, clock=None, home=110, away=106, age=3600),
        SUNS: snapshot(status=1, period=None, clock=None, home=0, away=0),
    }

    games = slate.get()

    assert slate.scoreboard_reads == 0 and slate.db_reads == ["_stored_today"]
    live = games[KNICKS]
    assert (live.status, live.period, live.game_clock, live.home_score, live.away_score) == (
        "in_progress", 2, "PT04M41.00S", 49, 51)
    assert (games[LAKERS].status, games[LAKERS].home_score, games[LAKERS].period) == ("final", 110, 4)
    assert (games[SUNS].status, games[SUNS].period, games[SUNS].game_clock) == ("scheduled", None, None)
    # What the snapshot does not carry is still the stored game's.
    assert (live.arena, live.start_time_et, live.home_team) == ("Madison Square Garden", "19:30", "NYK")


def test_before_the_first_tip_the_slate_is_as_stored_and_asks_the_nba_nothing(slate) -> None:
    slate.games = [stored(KNICKS, tip="21:00"), stored(LAKERS, "LAL", "PHX", tip="22:30")]

    games = slate.get()

    assert slate.scoreboard_reads == 0
    assert [(game.status, game.home_score, game.start_time_et) for game in games.values()] == [
        ("scheduled", None, "21:00"), ("scheduled", None, "22:30")]


def test_with_no_snapshot_of_a_game_that_should_be_on_the_scoreboard_is_read(slate) -> None:
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX")]
    slate.scoreboard = [listed(KNICKS, status=1, period=0, clock="", home=0, away=0)]

    games = slate.get()

    assert slate.scoreboard_reads == 1
    # Its period 0 and clock "" before the tip are null, as a snapshot of the same game has them.
    assert (games[KNICKS].status, games[KNICKS].period, games[KNICKS].game_clock, games[KNICKS].home_score) == (
        "scheduled", None, None, 0)
    # A stored game the scoreboard does not list is left as stored.
    assert (games[LAKERS].status, games[LAKERS].home_score, games[LAKERS].period) == ("scheduled", None, None)


def test_a_stalled_pipeline_falls_back_to_whichever_is_further_along(slate) -> None:
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX")]
    slate.snapshots = {
        KNICKS: snapshot(period=2, home=49, away=51, age=900),      # stopped a quarter of an hour ago
        LAKERS: snapshot(period=3, home=80, away=77, age=900),
    }
    slate.scoreboard = [
        listed(KNICKS, period=3, clock="PT10M00.00S", home=70, away=66),   # has moved on since
        listed(LAKERS, period=2, clock="PT01M00.00S", home=60, away=58),   # is still behind the snapshot
    ]

    games = slate.get()

    assert slate.scoreboard_reads == 1
    assert (games[KNICKS].period, games[KNICKS].home_score, games[KNICKS].game_clock) == (3, 70, "PT10M00.00S")
    assert (games[LAKERS].period, games[LAKERS].home_score, games[LAKERS].game_clock) == (3, 80, "PT04M41.00S")


def test_a_scoreboard_that_cannot_be_read_leaves_the_snapshots_there_are(slate) -> None:
    slate.games = [stored(KNICKS), stored(LAKERS, "LAL", "PHX")]
    slate.snapshots = {KNICKS: snapshot()}                           # LAKERS has none, so the scoreboard is asked
    slate.scoreboard = RuntimeError("NBA live API timeout")

    games = slate.get()

    assert slate.scoreboard_reads == 1
    assert (games[KNICKS].status, games[KNICKS].home_score) == ("in_progress", 49)
    assert (games[LAKERS].status, games[LAKERS].home_score) == ("scheduled", None)


def test_a_game_the_log_has_closed_is_not_reopened_by_a_stalled_snapshot(slate) -> None:
    slate.games = [{**stored(KNICKS), "status": "final", "home_score": 110, "away_score": 106}]
    slate.snapshots = {KNICKS: snapshot(period=3, home=80, away=77, age=7200)}

    for scoreboard in (RuntimeError("NBA live API timeout"), []):    # unreadable, or no longer listing the game
        slate.scoreboard = scoreboard
        game = slate.get()[KNICKS]
        assert (game.status, game.home_score, game.away_score, game.period) == ("final", 110, 106, None)
    assert slate.scoreboard_reads == 2


def test_another_date_is_the_stored_games_with_no_overlay_and_no_snapshot_read(slate) -> None:
    slate.games = [{**stored(KNICKS), "status": "final", "home_score": 110, "away_score": 106}]
    slate.snapshots = {KNICKS: snapshot()}

    games = slate.get(TODAY - timedelta(days=1))

    assert slate.db_reads == ["_stored_games"] and slate.scoreboard_reads == 0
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
    slate.scoreboard = [listed(KNICKS, status=1, period=0, clock="", home=0, away=0)]

    slate.get()
    assert slate.live_age_ms is None

    slate.snapshots = {KNICKS: snapshot()}
    slate.get(TODAY - timedelta(days=1))                              # another date reads no snapshot
    assert slate.live_age_ms is None
