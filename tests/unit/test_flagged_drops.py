"""
services/moves/flagged_drops.py: the players a move made after today's first tip drops (on today's ESPN
board, off tomorrow's), held where ESPN has them by the fill and refused by name in Dime's chips.
Without ESPN or Postgres: the boards are prebuilt LineupStates and the adapter is a fake.
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import LineupPlayer, LineupState
from services.moves import day_plan, flagged_drops, steering
from services.dime import proposals
from services.leagues.lineup_planner import Move, Plan

UT, BE = 11, 12
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=1, team_name="Paint Beasts", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=1)
WEMBY, GONE, STAYS = 5104157, 9000001, 9000002                  # ESPN ids
BEFORE_TIP = datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)  # 6 PM ET, the tip is at 7
AFTER_TIP = datetime(2026, 12, 23, 2, 5, tzinfo=timezone.utc)    # 9:05 PM ET


def player(pid, name, slot):
    return LineupPlayer(
        player_id=pid, name=name, team="SAS", lineup_slot_id=slot, lineup_slot=str(slot), eligible_slot_ids=[UT, BE],
        eligible_slots=["UT", "BE"], has_game_today=True, game_started=False, locked=False, playable=True,
        avg_points=40.0,
    )


def board(players, *, period=63, nba_date="2026-12-22"):
    return LineupState(
        provider=FantasyProvider.ESPN, team_name="Paint Beasts", espn_team_id=1, nba_date=nba_date,
        scoring_period_id=period, current_scoring_period_id=63, final_scoring_period_id=170,
        first_game_time_et="19:00", slot_counts={"11": 2, "12": 2}, players=players, can_write=True,
        roster_version="v1", fetched_at="now",
    )


def today():
    """Wemby starts, the gone player is on the bench tonight and a pickup made after the tip drops him."""
    return board([player(WEMBY, "Victor Wembanyama", UT), player(GONE, "Gone Tomorrow", BE),
                  player(STAYS, "Stays Around", BE)])


def tomorrow():
    return board([player(WEMBY, "Victor Wembanyama", UT), player(STAYS, "Stays Around", BE)],
                 period=64, nba_date="2026-12-23")


@pytest.fixture
def espn(monkeypatch):
    h = SimpleNamespace(reads=[], fails=False, board=tomorrow)

    class Adapter:
        async def read_lineup(self, team_id, league_info, *, fallback_slot_counts=None, now=None,
                              scoring_period_id=None, with_values=True, league_now=None):
            h.reads.append(scoring_period_id)
            h.league_now = league_now
            h.asked_for = league_info.espn_team_id
            if h.fails:
                raise RuntimeError("ESPN said no")
            return h.board()

    monkeypatch.setattr("services.leagues.providers.get_provider_adapter", lambda provider: Adapter())
    return h


def run(coro):
    return asyncio.run(coro)


@pytest.mark.unit
def test_after_the_tip_tomorrows_board_names_who_a_move_made_drops(espn):
    assert run(flagged_drops.read(21, LEAGUE, today(), now=AFTER_TIP)) == {GONE}
    assert espn.reads == [64]
    held = flagged_drops.held(today(), frozenset({GONE}))
    assert [(p.player_id, p.locked) for p in held.players] == [(WEMBY, False), (GONE, True), (STAYS, False)]
    assert not any(p.locked for p in today().players)


@pytest.mark.unit
def test_before_the_tip_on_a_later_day_or_off_espn_nothing_is_read(espn):
    assert run(flagged_drops.read(21, LEAGUE, today(), now=BEFORE_TIP)) == frozenset()
    later = today().model_copy(update={"scoring_period_id": 65, "nba_date": "2026-12-24"})
    assert run(flagged_drops.read(21, LEAGUE, later, now=AFTER_TIP)) == frozenset()
    yahoo = LEAGUE.model_copy(update={"provider": FantasyProvider.YAHOO})
    assert run(flagged_drops.read(21, yahoo, today(), now=AFTER_TIP)) == frozenset()
    assert espn.reads == []


@pytest.mark.unit
def test_a_tomorrow_that_cant_be_read_holds_nobody(espn):
    espn.fails = True
    assert run(flagged_drops.read(21, LEAGUE, today(), now=AFTER_TIP)) == frozenset()
    assert flagged_drops.held(today(), frozenset()) == today()


@pytest.mark.unit
def test_tomorrow_is_read_from_the_league_the_caller_has_read(espn):
    league_now = object()
    board_ = run(flagged_drops.held_board(21, LEAGUE, today(), now=AFTER_TIP, league_now=league_now))
    assert espn.league_now is league_now and [p.locked for p in board_.players] == [False, True, False]


@pytest.mark.unit
def test_tomorrow_is_read_for_todays_own_team_and_a_board_that_isnt_whole_holds_nobody(espn):
    renamed = LEAGUE.model_copy(update={"espn_team_id": None, "team_name": "Old Name"})
    assert run(flagged_drops.read(21, renamed, today(), now=AFTER_TIP)) == {GONE}
    assert espn.asked_for == 1   # today's resolved team, not a name match
    for wrong in ({"espn_team_id": 2}, {"scoring_period_id": 65}, {"players": []}):
        espn.board = lambda: tomorrow().model_copy(update=wrong)
        assert run(flagged_drops.read(21, LEAGUE, today(), now=AFTER_TIP)) == frozenset(), wrong


@pytest.mark.unit
def test_the_fill_plans_on_a_board_that_holds_him(espn, monkeypatch):
    planned = []

    async def plan(state, league_info, **kw):
        planned.append(state)
        return SimpleNamespace(fill=Plan((), (), "set"))

    async def no_verdicts(state, day, context=None):
        return None

    async def no_holds(team_id, day=None):
        return []

    async def gone(team_id, league_info, state, **kw):
        return flagged_drops.gone(state, tomorrow())

    monkeypatch.setattr(day_plan, "plan", plan)
    monkeypatch.setattr("services.nba.availability_service.board_verdicts", no_verdicts)
    monkeypatch.setattr(steering, "holds_for", no_holds)
    monkeypatch.setattr(flagged_drops, "read", gone)
    run(steering.team_fill(21, today(), LEAGUE))
    assert [p.player_id for p in planned[0].players if p.locked] == [GONE]


@pytest.mark.unit
def test_dimes_lineup_chip_that_moves_him_says_why():
    held = flagged_drops.held(today(), frozenset({GONE}))
    moves = [Move(GONE, BE, UT, "start", ""), Move(WEMBY, UT, BE, "bench", "")]
    assert proposals._lineup_problems(held, moves, frozenset({GONE})) == [
        "Gone Tomorrow is dropped already: a move made earlier takes him off tomorrow's roster, so ESPN won't "
        "move him today."]
    # Until then the chip is fine
    assert proposals._lineup_problems(today(), moves) == []


@pytest.mark.unit
def test_dimes_move_that_drops_him_says_why(monkeypatch):
    async def gone(team_id, league_info, state, **kw):
        return frozenset({GONE})

    async def nothing(*args, **kw):
        return None

    async def direct(name, fn, *args, **kw):
        return fn(*args, **kw)

    monkeypatch.setattr(flagged_drops, "read", gone)
    monkeypatch.setattr(proposals.roster_protection, "ids", lambda team_id: _done(frozenset()))
    monkeypatch.setattr(proposals.RosterTransactionService, "_validate", staticmethod(nothing))
    monkeypatch.setattr(proposals, "run_db", direct)
    monkeypatch.setattr(proposals, "_lane_holders", lambda team_id: set())
    monkeypatch.setattr(proposals, "_scheduled_drop", lambda team_id, pid: None)
    monkeypatch.setattr(proposals, "_pending_pickup_of", lambda team_id, pid: None)
    monkeypatch.setattr(proposals.waiting_pickups, "days", lambda team_id, besides=None: [])
    monkeypatch.setattr(proposals, "budget_block", lambda acq, d, *, pending=(): None)
    monkeypatch.setattr(proposals.steering, "holds_for", lambda team_id: _done([]))
    team = SimpleNamespace(team_id=21, user_id=11, league_info_json="{}", league_id=None, league=None)
    add = proposals._Who(9000003, None, "Free Agent", "SAS")
    out = proposals._Who(GONE, None, "Gone Tomorrow", "SAS")
    keep = proposals._Who(STAYS, None, "Stays Around", "SAS")
    day = datetime(2026, 12, 22).date()
    problems = run(proposals._problems(team, LEAGUE, today(), "transaction", add, out, day))
    assert problems == ["Gone Tomorrow is dropped already: a move made earlier takes him off tomorrow's roster, "
                        "so ESPN won't move him today."]
    assert run(proposals._problems(team, LEAGUE, today(), "transaction", add, keep, day)) == []


async def _done(value):
    return value
