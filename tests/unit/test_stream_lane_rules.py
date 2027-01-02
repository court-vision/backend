"""
services.moves.stream_lane_service's pure rules: the first day a pickup can count, the waiver gap
from the league's waiver period, the budget (limits, usage, pickups already scheduled), the
slots a pool player fills, the question the planner is asked from a board and a pool
(`lane_problem`: one spot, and several planned together), the projections of a plan, and how a
decision compares with the projection before it. The plan itself is the features service's
(`optimizer_client.answer_plan`) since Rust plan step 7c.
"""

from datetime import date, datetime, timezone

import pytest

from schemas.common import FantasyProvider
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.stream_lane import LanePlayer
from services.moves.stream_lane_service import (
    LaneDay,
    PendingPickup,
    PoolPlayer,
    compare_to_projection,
    first_open_period,
    lane_budget,
    lane_problem,
    projections_of,
    rehold_after_for,
)
from services.sports import BASKETBALL

PG, SG, SF, PF, C, G, F, UT, BE, IR = 0, 1, 2, 3, 4, 5, 6, 11, 12, 13
D0 = date(2026, 11, 16)                    # a Monday; ESPN day 28
TIP = datetime(2026, 11, 17, 0, 0, tzinfo=timezone.utc)    # 7 PM EST


def day(i, *teams, tip=TIP):
    return LaneDay(28 + i, date(2026, 11, 16 + i), frozenset(teams), tip if teams else None)


def acq(**kw):
    base = dict(per="matchup", limit=4, matchup_period_id=5, matchup_start=date(2026, 11, 16),
                matchup_end=date(2026, 11, 22), matchup_used=1, waiver_hours=24)
    base.update(kw)
    return AcquisitionState(**base)


def pending(period, *, add=900, drop=None, nba_date=None):
    return PendingPickup(1, period, nba_date or date(2026, 11, 16 + period - 28), add, drop)


# ---- timing --------------------------------------------------------------------------------


@pytest.mark.unit
def test_an_add_counts_for_today_until_its_first_tip():
    today = day(0, "DEN")
    assert first_open_period(today, datetime(2026, 11, 16, 23, 0, tzinfo=timezone.utc)) == 28   # 6 PM EST
    assert first_open_period(today, TIP) == 29                           # at the tip: tomorrow
    assert first_open_period(day(0), TIP) == 28                          # nobody plays: today is open


@pytest.mark.unit
@pytest.mark.parametrize("hours, gap", [(24, 2), (None, 2), (0, 1), (12, 2), (48, 3), (72, 4)])
def test_the_waiver_gap_follows_the_league(hours, gap):
    assert rehold_after_for(acq(waiver_hours=hours)) == gap


@pytest.mark.unit
def test_no_settings_mean_a_day_of_waivers():
    assert rehold_after_for(None) == 2


# ---- the budget ----------------------------------------------------------------------------


@pytest.mark.unit
def test_a_matchup_limit_leaves_its_room_less_what_is_scheduled_inside_the_matchup():
    days = [day(i, "DEN") for i in range(3)]
    inside, next_week = pending(29), pending(36, nba_date=date(2026, 11, 23))
    budget = lane_budget(acq(), days, [inside, next_week])
    assert budget.adds == 2 and budget.day_limits == (None, None, None)   # 4 - 1 used - 1 scheduled


@pytest.mark.unit
def test_a_season_cap_can_be_the_tighter_one():
    budget = lane_budget(acq(season_limit=10, season_used=9), [day(0, "DEN")], [])
    assert budget.adds == 1
    assert lane_budget(acq(limit=None, matchup_used=0, season_limit=None), [day(0)], []).adds is None


@pytest.mark.unit
def test_a_per_game_day_limit_is_the_matchup_s_total_and_caps_no_day():
    """One add for each day with games is a matchup total: two lanes may both switch on one day."""
    days = [day(i, "DEN") for i in range(3)]
    week = acq(per="game_day", per_game_day=1, game_days=7, limit=7, matchup_used=4)
    budget = lane_budget(week, days, [pending(29)])
    assert budget.adds == 2 and budget.day_limits == (None, None, None)
    unknown = acq(per="game_day", per_game_day=1, limit=None, matchup_used=4)    # no total yet: ESPN decides
    assert lane_budget(unknown, days, []) == lane_budget(None, days, [])


@pytest.mark.unit
def test_no_limits_mean_no_budget():
    assert lane_budget(None, [day(0)], [pending(28)]) == lane_budget(None, [day(0)], [])


# ---- slots ---------------------------------------------------------------------------------


@pytest.mark.unit
def test_combo_slots_follow_from_base_positions():
    assert BASKETBALL.start_slots(["PG", "G", "UT1", "UT2"]) == {PG, G, 8, UT}           # G/F
    assert BASKETBALL.start_slots(["SF", "PF", "F"]) == {SF, PF, F, 7, 8, 9, 10, UT}    # SG/SF, G/F, PF/C, F/C
    assert BASKETBALL.start_slots(["C"]) == {C, 9, 10, UT}


# ---- the plan ------------------------------------------------------------------------------


def player(pid, name, slot, team, *, eligible, avg=20.0, injury=None, pos=None):
    return LineupPlayer(player_id=pid, name=name, team=team, lineup_slot_id=slot, lineup_slot=str(slot),
                        eligible_slot_ids=list(eligible), eligible_slots=[str(s) for s in eligible],
                        avg_points=avg, injury_status=injury, default_position_id=pos)


def board(players, *, limits=None):
    return LineupState(provider=FantasyProvider.ESPN, team_name="T", nba_date="2026-11-16", scoring_period_id=28,
                       slot_counts={"0": 1, "4": 1, "11": 1, "12": 3, "13": 1}, players=players,
                       position_limits=limits or {}, roster_version="v", fetched_at="now", can_write=True)


HOLDER, GUARD, BIG, HURT = 1, 2, 3, 4
ROSTER = [
    player(HOLDER, "Holder", UT, "MIA", eligible=(SF, UT, BE), avg=15, pos=3),
    player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE), avg=30, pos=1),
    player(BIG, "Big", C, "BOS", eligible=(C, UT, BE), avg=25, pos=5),
    player(HURT, "Hurt", IR, "BOS", eligible=(C, UT, BE, IR), avg=40, injury="OUT", pos=5),
]
DAYS = [day(0, "MIA", "DEN"), day(1, "LAL"), day(2, "MIA", "LAL")]


def fa(pid, team, *, value=22.0, positions=("SF", "F"), pos=3, available_on=None):
    return PoolPlayer(pid, f"FA {pid}", team, BASKETBALL.start_slots([*positions, "UT1"]), value, pos, available_on)


def problem(pool, *, pending_=(), adds=None, limits=None, rehold=2, day_limits=(None, None, None), roster=ROSTER,
            holders=(HOLDER,), values=None, day_values=None):
    from services.moves.stream_lane_service import Budget
    return lane_problem(board(roster, limits=limits), list(holders), pool, DAYS, list(pending_),
                        Budget(adds, day_limits), rehold, values, day_values=day_values)


def worth(found, pid):
    """A holder's or a candidate's values on each day, as the planner is asked."""
    return next(s.values for s in [*found.holders, *found.candidates] if s.player_id == pid)


def rest(found, day):
    return {r.player_id: r.value for r in found.rest_by_day[day]}


@pytest.mark.unit
def test_the_spot_is_worth_its_player_on_each_day_his_team_plays():
    found = problem([])
    # The holder plays days 0 and 2; the guard and the big are the rest of the roster, IR left out
    assert worth(found, HOLDER) == (15.0, 0.0, 15.0) and found.candidates == []
    assert rest(found, 0) == {GUARD: 30.0, BIG: 0.0} and rest(found, 1) == {GUARD: 0.0, BIG: 0.0}
    assert found.slots == {0: 1, 4: 1, 11: 1, 12: 3, 13: 1} and found.rehold_after == 2


@pytest.mark.unit
def test_a_stream_is_priced_on_its_own_night_off_the_live_projection():
    """FA 12 averages less, but starts tomorrow while his team's starter sits: priced on the night."""
    pool = [fa(10, "LAL", value=22.0), fa(12, "LAL", value=14.0)]
    assert [worth(problem(pool), pid) for pid in (10, 12)] == [(0.0, 22.0, 22.0), (0.0, 14.0, 14.0)]
    priced = {10: (None, 18.0, 18.0), 12: (None, 31.0, 12.0)}
    found = problem(pool, day_values=priced)
    assert [worth(found, pid) for pid in (10, 12)] == [(0.0, 18.0, 18.0), (0.0, 31.0, 12.0)]


@pytest.mark.unit
def test_the_roster_is_priced_by_the_night_too_and_a_day_or_player_left_out_keeps_his_average():
    # The holder is questionable for day 0 and himself by day 2; the guard has no price at all.
    found = problem([], day_values={HOLDER: (6.0, None, 17.5)})
    assert worth(found, HOLDER) == (6.0, 0.0, 17.5) and rest(found, 0)[GUARD] == 30.0
    # A night the prices leave out (his team plays, the projection has no figure) keeps the average.
    assert worth(problem([], day_values={HOLDER: (None, None, 17.5)}), HOLDER) == (15.0, 0.0, 17.5)
    # Listed out is still worth nothing, whatever the morning's projection thought.
    hurt = [player(HOLDER, "Holder", UT, "MIA", eligible=(SF, UT, BE), avg=15, pos=3, injury="OUT"), *ROSTER[1:]]
    assert worth(problem([], roster=hurt, day_values={HOLDER: (6.0, None, 17.5)}), HOLDER) == (0.0, 0.0, 0.0)


@pytest.mark.unit
def test_a_value_function_is_never_overridden_by_the_engine_s_prices():
    """The agent asks for a category: the plan is in that category's units, whatever the points prices say."""
    pool = [fa(10, "LAL", value=22.0)]
    blocks = {HOLDER: 1.0, 10: 2.5, GUARD: 0.5, BIG: 3.0}
    with_prices = problem(pool, adds=1, values=blocks, day_values={10: (None, 99.0, 99.0), HOLDER: (99.0, None, 99.0)})
    assert with_prices == problem(pool, adds=1, values=blocks)
    assert worth(with_prices, 10) == (0.0, 2.5, 2.5) and worth(with_prices, HOLDER) == (1.0, 0.0, 1.0)


@pytest.mark.unit
def test_the_lanes_day_values_are_each_players_expected_points_on_each_plan_day(monkeypatch):
    """Off the pricing engine (`stream_rank.player_prices`, the features service's season route),
    by ESPN id; a player it doesn't price is left out, and a failure is the lane's to wait on."""
    import asyncio

    from services.moves import stream_lane_service as lanes
    from services.numbers import stream_rank
    from services.numbers.optimizer_client import unavailable

    d0, d1, d2 = (d.nba_date for d in DAYS)
    asked = {}

    async def player_prices(league_info, nba_ids, *, days=(), context=None, **kw):
        asked.update(ids=sorted(nba_ids), days=list(days), context=context)
        return {501: stream_rank.PlayerPrices(20.0, (6.0, None, 15.0)),
                510: stream_rank.PlayerPrices(10.0, (None, 10.0, 10.0)),
                520: stream_rank.PlayerPrices(9.0, None)}

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(lanes, "run_db", direct)
    monkeypatch.setattr(BASKETBALL, "player_ids", lambda ids: {HOLDER: 501, 10: 510, 11: 520})
    monkeypatch.setattr(stream_rank, "player_prices", player_prices)

    found = asyncio.run(lanes.lane_day_values(None, [HOLDER, 10, 11, 77], [d0, d1, d2], context={"team_id": 21}))

    assert found == {HOLDER: (6.0, None, 15.0), 10: (None, 10.0, 10.0)}         # 77 has no NBA id, 11 no nights
    assert asked == {"ids": [501, 510, 520], "days": [d0, d1, d2], "context": {"team_id": 21}}
    # and the planner is asked with them as given
    plan = problem([fa(10, "LAL", value=22.0)], adds=1, day_values=found)
    assert (worth(plan, HOLDER), worth(plan, 10)) == ((6.0, 0.0, 15.0), (0.0, 10.0, 10.0))

    async def down(*a, **k):
        raise unavailable()

    monkeypatch.setattr(stream_rank, "player_prices", down)
    with pytest.raises(Exception, match="pricing engine couldn't answer"):
        asyncio.run(lanes.lane_day_values(None, [HOLDER], [d0]))


@pytest.mark.unit
def test_who_the_plan_may_not_take():
    pool = [
        fa(10, "LAL"),
        fa(11, "LAL", pos=5, positions=("C",)),          # a third C over the league's cap of two: no room for him
        fa(12, "LAL", available_on=date(2026, 11, 19)),  # clears waivers after the horizon
        fa(GUARD, "DEN"),                                # on the roster
        fa(14, "PHX"),                                   # already scheduled
        fa(10, "LAL", value=99),                         # the pool listing a player twice: the first counts
        fa(15, "LAL", available_on=date(2026, 11, 17)),  # clears waivers for day 1
    ]
    found = problem(pool, pending_=[pending(29, add=14)], limits={"5": 2}, adds=1)
    assert [c.player_id for c in found.candidates] == [10, 11, 15]
    assert worth(found, 10) == (0.0, 22.0, 22.0) and found.candidates[2].available_from == 1
    assert found.position_room == {5: [0, 0, 0]} and found.adds == 1


@pytest.mark.unit
def test_a_scheduled_pickup_that_fills_a_capped_position_closes_it_to_the_plan():
    """One C on the roster under a cap of two, and a pickup for day 2 adds a C (for the guard): the
    room for a free-agent C closes on day 2."""
    pool = [fa(11, "LAL", pos=5, positions=("C",)), fa(14, "PHX", pos=5, positions=("C",))]
    found = problem(pool, pending_=[pending(30, add=14, drop=GUARD)], limits={"5": 2}, roster=ROSTER[:3], adds=1)
    assert found.position_room == {5: [1, 1, 0]} and [c.player_id for c in found.candidates] == [11]


@pytest.mark.unit
def test_a_scheduled_pickup_that_drops_a_capped_position_opens_it_from_its_day():
    """At the cap of two Cs (the big and the hurt one on IR), a pickup for day 1 drops the big: a free-agent C
    may take the spot from day 1, not before."""
    pool = [fa(11, "LAL", pos=5, positions=("C",)), fa(15, "OKC")]
    found = problem(pool, pending_=[pending(29, add=15, drop=BIG)], limits={"5": 2}, adds=1)
    assert found.position_room == {5: [0, 1, 1]} and [c.player_id for c in found.candidates] == [11]


@pytest.mark.unit
def test_an_out_player_and_ir_are_worth_nothing():
    roster = [p if p.player_id != HOLDER else p.model_copy(update={"injury_status": "OUT"}) for p in ROSTER]
    found = problem([], roster=roster)
    assert worth(found, HOLDER) == (0.0, 0.0, 0.0) and HURT not in rest(found, 0)


@pytest.mark.unit
def test_a_scheduled_pickup_joins_the_rest_of_the_roster_on_its_day():
    """A UT-only pickup for day 2 is in the rest of the roster from that day."""
    utility = fa(14, "MIA", value=40, positions=())
    found = problem([utility], pending_=[pending(30, add=14)])
    assert 14 not in rest(found, 1) and rest(found, 2)[14] == 40.0 and found.candidates == []


@pytest.mark.unit
def test_closed_days_reach_the_planner():
    assert problem([fa(10, "LAL")], adds=1, day_limits=(None, 0, None)).day_limits == (None, 0, None)


# ---- several spots ---------------------------------------------------------------------------


@pytest.mark.unit
def test_two_spots_are_asked_together_and_neither_is_in_the_rest_of_the_roster():
    roster = [ROSTER[0], ROSTER[1], ROSTER[2].model_copy(update={"team": "DEN"})]
    found = problem([fa(10, "LAL"), fa(11, "LAL")], roster=roster, holders=(HOLDER, BIG), adds=1)
    assert [h.player_id for h in found.holders] == [HOLDER, BIG]
    assert worth(found, BIG) == (25.0, 0.0, 0.0) and all(rest(found, d).keys() == {GUARD} for d in range(3))


# ---- the value function ----------------------------------------------------------------------


@pytest.mark.unit
def test_values_stand_in_for_the_boards_and_the_pools_and_a_player_left_out_is_worth_nothing():
    """Under a value function (blocks, the matchup), each player's worth is read from it: the free
    agent worth 22 on the board is worth 3 to it, the holder 1, and the guard nothing at all."""
    found = problem([fa(10, "LAL")], adds=1, values={HOLDER: 1.0, 10: 3.0, BIG: 2.0})
    assert (worth(found, HOLDER), worth(found, 10)) == ((1.0, 0.0, 1.0), (0.0, 3.0, 3.0))
    assert rest(found, 0) == {GUARD: 0.0, BIG: 0.0}
    # A free agent the function leaves out is worth nothing to it.
    assert worth(problem([fa(10, "LAL")], adds=1, values={HOLDER: 1.0}), 10) == (0.0, 0.0, 0.0)


@pytest.mark.unit
def test_a_scheduled_pickup_and_the_roster_are_never_candidates_for_the_joint_plan():
    found = problem([fa(GUARD, "LAL", value=99), fa(900, "LAL", value=99)], pending_=[pending(29)])
    assert found.candidates == []


# ---- the projection --------------------------------------------------------------------------


NAMES = {HOLDER: LanePlayer(player_id=HOLDER, name="Holder", team="MIA"),
         10: LanePlayer(player_id=10, name="FA 10", team="LAL")}
AS_OF = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)


def planned(spots, marginals, hold_values, switches):
    from services.numbers.multi_stream_planner import MultiStreamPlan, Switch
    return MultiStreamPlan(
        holder_ids=tuple(s[0] for s in spots), spots=tuple(spots),
        stretches=(), day_values=(), value=sum(map(sum, marginals)), hold_value=sum(hold_values),
        adds=len(switches), switches=tuple(Switch(*sw) for sw in switches), optimal=True,
        marginals=tuple(marginals), hold_values=tuple(hold_values))


@pytest.mark.unit
def test_the_projection_lists_each_days_holder_and_switch():
    p = planned([(HOLDER, 10, 10)], [(15.0, 22.0, 22.0)], [30.0], [(1, 0, HOLDER, 10)])
    (proj,) = projections_of(p, DAYS, NAMES, adds_left=1, rehold_after=2, now=AS_OF)
    assert [(d.scoring_period_id, d.player.player_id, d.value, d.switch) for d in proj.days] == [
        (28, HOLDER, 15.0, False), (29, 10, 22.0, True), (30, 10, 22.0, False)]
    assert (proj.value, proj.hold_value, proj.gain, proj.adds, proj.adds_left) == (59.0, 30.0, 29.0, 1, 1)
    assert proj.lanes == 1


@pytest.mark.unit
def test_each_spots_projection_counts_its_own_switches_and_shares_the_budget():
    p = planned([(HOLDER,) * 3, (BIG, 10, 10)], [(15.0, 0.0, 15.0), (25.0, 22.0, 22.0)], [30.0, 25.0],
                [(1, 1, BIG, 10)])
    names = {**NAMES, BIG: LanePlayer(player_id=BIG, name="Big", team="DEN")}
    holder, big = projections_of(p, DAYS, names, adds_left=1, rehold_after=2, now=AS_OF)
    assert (holder.adds, big.adds, holder.lanes, big.adds_left) == (0, 1, 2, 1)
    assert holder.gain == 0 and big.gain == round(big.value - big.hold_value, 2) > 0
    assert [d.switch for d in big.days] == [False, True, False]


def _shown(*holders):
    return {"days": [{"scoring_period_id": 28 + i, "player": NAMES[h].model_dump(mode="json")}
                     for i, h in enumerate(holders)]}


@pytest.mark.unit
def test_a_decision_compared_with_the_projection_before_it():
    shown = _shown(HOLDER, 10, 10)
    assert compare_to_projection(shown, 29, 10, HOLDER, frozenset({10}))[1] == "as_projected"
    who, why = compare_to_projection(shown, 29, 11, HOLDER, frozenset({11}))
    assert (who.player_id, why) == (10, "projected_gone")           # 10 is no longer one it could take
    assert compare_to_projection(shown, 29, 11, HOLDER, frozenset({10, 11}))[1] == "replanned"
    assert compare_to_projection(shown, 28, 10, HOLDER, frozenset({10}))[1] == "replanned"   # kept, now switches
    assert compare_to_projection(None, 29, 10, HOLDER, frozenset()) == (None, None)
    assert compare_to_projection(shown, 31, 10, HOLDER, frozenset()) == (None, None)
