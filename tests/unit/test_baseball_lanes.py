"""A streamed spot in baseball (`services.moves.stream_lane_service`): a pitcher fills a pitcher's slot on the day he
starts and is worth nothing on those between, a league's limit on starts is part of the question, and a plan can be
read where no move is sent yet. What the planner makes of it is the features service's (`tests/baseball_starts.rs`).
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from typestry.features import NightAs

from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import LineupLimit, LineupPlayer, LineupState
from services.moves import stream_lane_service as lanes
from services.moves.move_door import RosterWriteBlocked
from services.moves.stream_lane_service import Budget, LaneDay, PendingPickup, PoolPlayer, lane_problem, starts_left
from services.numbers import optimizer_client, stream_rank
from services.numbers.multi_stream_planner import Streamer
from services.sports import BASEBALL, BASKETBALL

pytestmark = pytest.mark.unit

INFO = LeagueInfo(provider=FantasyProvider.ESPN, league_id=78, team_name="Mine", year=2026, sport="mlb", espn_team_id=1)
MON = date(2026, 5, 4)
DAYS = [LaneDay(41 + i, MON + timedelta(i), frozenset(teams), None)
        for i, teams in enumerate([{"SEA", "BOS"}, {"SEA", "BOS", "LAD"}, {"SEA", "LAD"}])]
CATCHER, UTIL, P, SP_SLOT, RP_SLOT, BENCH, IL = 0, 12, 13, 14, 15, 16, 17
ACE, BAT, TWO_WAY, HURT, NEW = 1, 2, 3, 4, 10
HITS: NightAs = {"kind": 0, "starts": 0.0}


def pitches(starts: float) -> NightAs:
    return {"kind": 1, "starts": starts}


#: The ace starts on Monday, and may on Wednesday. The man of both kinds hits but for Tuesday, when he pitches.
TURNS = {ACE: (pitches(1.0), None, pitches(0.25)), BAT: (HITS, HITS, None), TWO_WAY: (HITS, pitches(0.9), HITS),
         NEW: (None, pitches(0.95), None)}
VALUES = {ACE: (14.0, 0.0, 3.5), BAT: (2.5, 2.4, None), TWO_WAY: (3.0, 12.0, 3.0), NEW: (0.0, 13.0, 0.0)}


def player(pid, slot, team, eligible, **more):
    return LineupPlayer(player_id=pid, name=f"Player {pid}", team=team, lineup_slot_id=slot, lineup_slot=str(slot),
                        eligible_slot_ids=list(eligible), eligible_slots=[str(s) for s in eligible], avg_points=9.0,
                        **more)


def board(limit=None, **more):
    return LineupState(
        provider=FantasyProvider.ESPN, sport="mlb", team_name="Mine", nba_date=MON.isoformat(), scoring_period_id=41,
        slot_counts={"0": 1, "12": 1, "13": 2, "16": 3, "17": 1}, roster_version="v", fetched_at="now",
        limit=limit and LineupLimit(stat="gs", label="Starts", last_day=MON + timedelta(6), **limit),
        players=[player(ACE, SP_SLOT, "SEA", (P, SP_SLOT, BENCH, IL), **more), player(BAT, CATCHER, "BOS", (CATCHER, UTIL, BENCH, IL)),
                 player(TWO_WAY, UTIL, "LAD", (UTIL, P, SP_SLOT, BENCH, IL)), player(HURT, IL, "LAD", (P, RP_SLOT, BENCH, IL))])


def agent(pid, team="LAD", eligible=(P, SP_SLOT)):
    return PoolPlayer(pid, f"Player {pid}", team, frozenset(eligible), 9.0)


def problem(holders=(ACE,), pool=(agent(NEW),), pending=(), **more):
    return lane_problem(board(), list(holders), list(pool), DAYS, list(pending), Budget(3, (None,) * 3), 2,
                        day_values=VALUES, turns=TURNS, **more)


# ---- the question ----


def test_a_pitcher_is_worth_the_day_he_starts_and_says_how_likely_that_is():
    found = problem(starts_left=5)
    ace, new = found.holders[0], found.candidates[0]
    # His team doesn't play on Tuesday for the free agent's first day, and the ace rests whenever he doesn't start
    assert ace.values == (14.0, 0.0, 3.5) and ace.starts == (1.0, 0.0, 0.25)
    assert new.values == (0.0, 13.0, 0.0) and new.starts == (0.0, 0.95, 0.0)
    assert (found.sport, found.starts_left, found.slots) == ("mlb", 5, {0: 1, 12: 1, 13: 2, 16: 3, 17: 1})


def test_a_man_of_both_kinds_takes_the_slots_of_what_he_is_that_day():
    days = [{p.player_id: p for p in rest}[TWO_WAY] for rest in problem().rest_by_day]
    assert [(sorted(p.eligible), p.starts) for p in days] == [([UTIL], 0.0), ([P, SP_SLOT], 0.9), ([UTIL], 0.0)]
    # As a stream he says what he is each day, and the planner keeps him to the slots of that
    his = problem(holders=[TWO_WAY]).holders[0]
    assert (his.eligible, his.kinds) == ({UTIL, P, SP_SLOT}, (0, 1, 0))


def test_the_bench_counts_and_the_injured_list_does_not():
    assert {p.player_id for p in problem().rest_by_day[0]} == {BAT, TWO_WAY}


def test_a_pickup_already_scheduled_pitches_on_his_day():
    found = problem(pool=[agent(NEW)], pending=[PendingPickup(1, 42, MON + timedelta(1), NEW, BAT)])
    assert found.candidates == []
    monday, tuesday = ({p.player_id: p for p in rest} for rest in found.rest_by_day[:2])
    assert set(monday) == {BAT, TWO_WAY} and set(tuesday) == {NEW, TWO_WAY}
    assert (tuesday[NEW].value, tuesday[NEW].starts, tuesday[NEW].eligible) == (13.0, 0.95, {P, SP_SLOT})


def test_what_the_planner_is_sent_names_the_sport_and_the_starts():
    found = problem(starts_left=2)
    sent: Any = optimizer_client.plan_request(found.holders, found.candidates, found.rest_by_day, found.slots, adds=3,
                                              sport=found.sport, starts_left=found.starts_left)
    assert (sent["sport"], sent["starts_left"]) == ("mlb", 2.0)
    assert sent["holders"][0]["starts"] == [1.0, 0.0, 0.25] and sent["holders"][0]["kinds"] == [1, None, 1]
    # Only who starts says so: a hitter's night is as basketball's
    tuesday = {p["player_id"]: p for p in sent["rest_by_day"][1]}
    assert tuesday[TWO_WAY]["starts"] == 0.9 and "starts" not in tuesday[BAT]
    assert "starts_left" not in optimizer_client.plan_request([], [], [], {}, adds=None)
    plain: Any = optimizer_client.plan_request([Streamer(1, (1.0,), frozenset({0}))], [], [[]], {0: 1}, adds=None)
    assert not {"kinds", "starts"} & set(plain["holders"][0])


# ---- the league's limit ----


@pytest.mark.parametrize("limit, first, left", [
    (None, MON, None),
    ({"most": 12.0, "before": 8.0}, MON, 4),
    ({"most": 12.0, "before": 8.0, "today": 1.0}, MON, 3),
    # A plan that begins tomorrow leaves room for the ace, who starts tonight, and none for the man on the bench
    ({"most": 12.0, "before": 8.0}, MON + timedelta(1), 3),
    ({"most": 12.0, "before": 14.0}, MON, 0),
    # A fortnight's limit isn't a whole number: the day that reaches it counts
    ({"most": 20.5, "before": 20.0}, MON, 1),
])
def test_the_starts_a_league_has_left(limit, first, left):
    tonight = {ACE: (pitches(1.0),), TWO_WAY: (pitches(0.0),), HURT: (pitches(1.0),)}
    assert starts_left(board(limit), first, tonight, BASEBALL) == left


@pytest.mark.parametrize("today, left", [
    (1.0, 3),       # the league has counted his start
    (0.0, 3),       # his team is in the first of two games and he starts the second: it is still to come
])
def test_a_start_of_a_team_that_plays_already_counts_once(today, left):
    started = board({"most": 12.0, "before": 8.0, "today": today}, game_started=True)
    assert starts_left(started, MON + timedelta(1), {ACE: (pitches(1.0),)}, BASEBALL) == left


def test_a_start_nobody_expected_leaves_the_others_to_come():
    day = board({"most": 12.0, "before": 8.0, "today": 1.0})
    day.players[1].game_started = True
    assert starts_left(day, MON + timedelta(1), {ACE: (pitches(1.0),), BAT: (HITS,)}, BASEBALL) == 2


# ---- what it is asked with ----


def test_a_day_between_two_starts_is_worth_nothing_and_one_past_the_engine_keeps_the_average(monkeypatch):
    days = [MON, MON + timedelta(1), MON + timedelta(stream_rank.REACH_DAYS + 1)]

    async def player_prices(_league, ids, *, days=(), context=None, **_more):
        assert sorted(ids) == [ACE, BAT]
        return {ACE: stream_rank.PlayerPrices(2.8, (14.0, None, None), (pitches(1.0), None, None)),
                BAT: stream_rank.PlayerPrices(2.4, (2.5, None, None), None)}

    async def direct(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(stream_rank, "player_prices", player_prices)
    monkeypatch.setattr(lanes, "run_db", direct)
    monkeypatch.setattr(BASEBALL, "player_ids", lambda ids: {i: i for i in ids})
    monkeypatch.setattr(BASEBALL, "today", lambda: MON)
    nights, turns = asyncio.run(lanes.lane_nights(INFO, [ACE, BAT], days))
    assert nights == {ACE: (14.0, 0.0, None), BAT: (2.5, None, None)}      # no turns, no rest days to tell apart
    assert turns == {ACE: (pitches(1.0), None, None)}


def test_a_free_agent_s_slots_and_his_team_s_days():
    names = ["SP", "P", "RP", "BE", "nothing ESPN has"]
    assert BASEBALL.start_slots(names) == {P, SP_SLOT, RP_SLOT}
    assert BASEBALL.start_slots(["CF", "OF", "UTIL"]) == {5, 9, UTIL}
    assert BASEBALL.team_code("SEA") == "SEA"
    assert BASKETBALL.start_slots(["PG", "G"]) == {0, 5, 8, 11}           # the paired one follows, and anybody takes UT


def test_the_first_game_of_a_day_is_the_earliest_with_a_time(monkeypatch):
    games = [SimpleNamespace(game_date=MON, home_team_id="SEA", away_team_id="BOS", start_time_et=at)
             for at in (time(19, 5), None, time(13, 10))]
    monkeypatch.setattr(BASEBALL, "games", lambda days: {MON: games})
    assert BASEBALL.first_start(MON) == time(13, 10) and BASEBALL.first_start(MON + timedelta(1)) is None
    day, off = lanes._days(41, 42, 41, MON, BASEBALL)
    assert (day.teams, day.first_tip) == ({"SEA", "BOS"}, datetime(2026, 5, 4, 17, 10, tzinfo=timezone.utc))
    assert (off.teams, off.first_tip, off.nba_date) == (frozenset(), None, MON + timedelta(1))


# ---- planned, not started ----


@pytest.mark.parametrize("reads, to_start, open_", [(True, False, True), (True, True, False), (False, False, False)])
def test_a_spot_is_planned_wherever_its_days_are_read_and_started_only_where_moves_are_sent(monkeypatch, reads, to_start, open_):
    class Read(Exception):
        pass

    def adapter(_provider):
        return SimpleNamespace(capabilities=lambda _info: SimpleNamespace(transactions=False, lineup_read=reads))

    def slots(_team):
        raise Read

    monkeypatch.setattr(lanes, "get_provider_adapter", adapter)
    monkeypatch.setattr(lanes, "_roster_slots", slots)
    with pytest.raises(Read if open_ else RosterWriteBlocked):
        asyncio.run(lanes.StreamLaneService._setup(SimpleNamespace(team_id=1), INFO, ACE, datetime.now(timezone.utc), to_start=to_start))
