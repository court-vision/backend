"""A football team's own board (services/leagues/lineup_read_service.py) and what is read off it: when its games lock, the
seats and marks Home shows, the lineup of a finished week, and Dime saying no. The league is invented
(tests/football_league.py)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from freezegun import freeze_time
from structlog.testing import capture_logs

from cv_core.errors import BadRequestError
from cv_core.sports import NFL
from schemas.common import FantasyProvider, LeagueInfo
from services.nba import availability_service
from services.moves import day_plan
from services.leagues import lineup_read_service, lineup_snapshot_service
from services.desks import team_overview_service
from services.dime import tools
from services.leagues.espn_service import EspnService
from services.leagues.lineup_planner import Move, PlannerPlayer, untouchable_slot_ids, validate_moves
from services.leagues.lineup_read_service import LineupReadService
from services.sports.football import Football
from tests import football_league as fl

pytestmark = pytest.mark.unit

INFO = LeagueInfo(provider=FantasyProvider.ESPN, league_id=77, team_name="Mine", year=2026, sport="nfl", espn_team_id=1)


@pytest.fixture(autouse=True)
def espn(monkeypatch):
    """ESPN's answers and the week's games, on Sunday afternoon; `asked` holds the weeks ESPN was asked for."""
    asked: list[int | None] = []

    async def fetch_league(_info, _views, *, scoring_period_id=None, roster_for=None, **_):
        asked.append(scoring_period_id)
        return fl.payload()

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(EspnService, "fetch_league", staticmethod(fetch_league))
    monkeypatch.setattr(lineup_read_service, "run_db", run_db)
    monkeypatch.setattr(lineup_snapshot_service, "run_db", run_db)
    monkeypatch.setattr(Football, "games", lambda self, days: fl.games(days))
    monkeypatch.setattr(Football, "box_scores", lambda self, ids, days: {})
    with freeze_time(fl.NOW):
        yield asked


@pytest.fixture
def board():
    return asyncio.run(LineupReadService.read(1, INFO, with_values=False))


def test_a_board_is_a_week_and_each_game_has_its_own_date(board):
    assert (board.sport, board.nba_date, board.scoring_period_id) == ("nfl", "2026-12-29", 17)
    assert (board.first_game_time_et, board.first_game_date) == ("20:15", "2026-12-31")
    assert [s.slot for s in board.slots] == ["QB", "RB", "WR", "TE", "FLEX", "D/ST", "K", "BE", "IR"]
    quarterback, back, end, *_ = board.players
    assert (quarterback.opponent, quarterback.game_time_et, quarterback.game_date, quarterback.locked) == (
        "vs CIN", "13:00", "2027-01-03", True)
    assert (back.opponent, back.game_time_et, back.game_started, back.locked) == ("@ DEN", "16:25", False, False)
    assert (end.lineup_slot, end.game_date, end.game_started) == ("TE", "2026-12-31", True)
    assert back.eligible_slots == ["RB", "RB/WR", "FLEX", "OP", "BE", "IR"]


def test_a_week_that_isnt_ahead_is_refused(espn):
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(LineupReadService.read(1, INFO, with_values=False, scoring_period_id=16))
    assert refused.value.error_code == "SCORING_PERIOD_OUT_OF_RANGE"


def test_home_draws_every_seat_and_the_next_kickoff_that_locks_one(board):
    now = fl.NOW.replace(tzinfo=dt.timezone.utc)
    tonight = team_overview_service.tonight_of(board, {}, {"SF": 2, "BUF": 3}, now, points_league=True)
    assert [(s.slot, s.mark, s.player_id) for s in tonight.seats] == [
        ("QB", "live", 101), ("RB", "later", 102), ("RB", "empty", None), ("WR", "empty", None), ("WR", "empty", None),
        ("TE", "final", 103), ("FLEX", "empty", None), ("D/ST", "empty", None), ("K", "empty", None)]
    assert {p.player_id: p.mark for p in tonight.bench} == {104: "live", 105: "out"}
    assert (tonight.next_lock_et, tonight.next_lock_at) == (
        "16:25", dt.datetime(2027, 1, 3, 21, 25, tzinfo=dt.timezone.utc))


# ---- moves -----------------------------------------------------------------


def planner_player(player_id: int, slot: int, position: int, locked: bool = False) -> PlannerPlayer:
    return PlannerPlayer(player_id=player_id, name=f"Player {player_id}", slot_id=slot, locked=locked, has_game=True, injury_status=None,
                         eligible_slot_ids=frozenset(fl.SLOTS[position]), sport=NFL)


COUNTS = {0: 1, 2: 2, 4: 2, 6: 1, 16: 1, 17: 1, 20: 6, 21: 1, 23: 1}


@pytest.mark.parametrize("move, code", [
    (Move(104, 20, 23), None),                  # a receiver off the bench into the flex
    (Move(104, 20, 2), "INELIGIBLE"),         # and not into a running back's seat
    (Move(103, 6, 20), "LOCKED"),        # his game was on Thursday
])
def test_moves_go_by_footballs_slots(move, code):
    players = [planner_player(103, 6, fl.TE, locked=True), planner_player(104, 20, fl.WR)]
    errors = validate_moves(players, COUNTS, [move])
    assert [e.code for e in errors] == ([] if code is None else [code])


def test_the_planner_is_told_footballs_slots():
    rules = day_plan.rules(NFL)
    assert (rules["bench"], rules["ir"]) == (20, 21)
    assert {0, 2, 4, 6, 16, 17, 23} <= set(rules["active"]) and not {20, 21} & set(rules["active"])
    assert not untouchable_slot_ids(NFL) & NFL.active_slot_ids


def test_a_sent_lineup_and_an_empty_seat_are_told_in_footballs_words():
    from services.moves import lineup_editor_service as editor

    board = SimpleNamespace(sport="nfl", players=[SimpleNamespace(player_id=104, name="Player 104")])
    (made,) = editor._describe([Move(104, 20, 23)], board)
    assert (made.role, made.from_slot, made.to_slot) == ("start", "BE", "FLEX")
    empty = SimpleNamespace(unfilled=[SimpleNamespace(player_id=103, name="Player 103", slot_id=6, reason="out")])
    assert editor.unfilled_results(empty, NFL)[0].slot == "TE"


# ---- a finished week --------------------------------------------------------


def test_a_finished_weeks_lineup_is_read_by_its_week_and_named_by_the_sport(espn):
    body = asyncio.run(lineup_snapshot_service._history_from_espn(INFO, fl.WEEK_16, {1: "Mine", 2: "Theirs"}))
    assert espn == [16]
    assert [(p.lineup_slot, p.position, p.nba_player_id) for p in body[1].players] == [
        ("QB", "QB", 101), ("RB", "RB", 102), ("TE", "TE", 103), ("BE", "WR", 104), ("BE", "WR", 105)]
    assert [p.lineup_slot for p in body[2].players] == ["QB", "RB", "D/ST"]


def test_the_week_under_way_is_no_history(espn):
    assert asyncio.run(lineup_snapshot_service._history_from_espn(INFO, fl.WEEK_17, {1: "Mine"})) == {}


# ---- Dime -------------------------------------------------------------------


def test_our_verdicts_are_never_asked_about_football_players(board, monkeypatch):
    """They go by the NBA's ids, and a football player's could be somebody's there."""
    async def today(ids, _day):
        raise AssertionError(f"asked about {ids}")

    monkeypatch.setattr(availability_service.AvailabilityService, "today", staticmethod(today))
    with capture_logs() as logs:
        assert asyncio.run(availability_service.board_verdicts(board, fl.WEEK_17)) is None
    assert logs == []


def test_dime_says_it_doesnt_know_football_yet(monkeypatch):
    row = SimpleNamespace(team_id=7, league=SimpleNamespace(sport="nfl"), league_info=json.dumps({"sport": "nfl"}))

    async def run_db(_name, fn, *args):
        return row

    monkeypatch.setattr(tools, "run_db", run_db)
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(tools._owned_team(SimpleNamespace(user_id=42), 7))
    assert refused.value.error_code == "SPORT_NOT_SUPPORTED"
