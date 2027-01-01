"""
The audit's rows 5, 6 and 9 (James's pick, 2026-12-08), as Dime reads them:

- roster % across ESPN on get_player_status and get_free_agents rows, and get_ownership_trends;
- get_injury_beneficiaries, who absorbs an absent starter's minutes;
- get_bench_points, points left on the bench in hindsight (services/numbers/bench_points.py), by day and week.

The services are stubbed; the hindsight lineup is tested on its own below.
"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from cv_core.errors import AppError
from services.numbers import bench_points as bp
from services.dime import agent, signals, tools
from services.desks.past_week_service import TeamDay

pytestmark = pytest.mark.unit

PG, SG, C, UT, BE, IR = 0, 1, 4, 11, 12, 13
MON, TUE = date(2026, 12, 7), date(2026, 12, 8)


def run(coro):
    return asyncio.run(coro)


def seat(espn_id, slot, points, eligible=(PG, SG, UT), name=None):
    return bp.Seat(espn_id=espn_id, name=name or f"P{espn_id}", slot_id=slot, eligible=frozenset(eligible),
                   points=points)


# ---- the definitions ----------------------------------------------------------------------


@pytest.mark.parametrize("tool, model", [
    (signals.GET_OWNERSHIP_TRENDS, signals.OwnershipTrendsInput),
    (signals.GET_INJURY_BENEFICIARIES, signals.InjuryBeneficiariesInput),
    (signals.GET_BENCH_POINTS, signals.BenchPointsInput),
])
def test_the_definitions_match_their_inputs_and_carry_no_digits(tool, model):
    assert set(tool["input_schema"]["properties"]) == set(model.model_fields)
    assert set(tool["input_schema"].get("required", [])) == {n for n, f in model.model_fields.items() if f.is_required()}
    assert tool["input_schema"]["additionalProperties"] is False
    assert not any(ch.isdigit() for ch in tool["description"])
    assert tool["name"] in agent.STATUS


def test_the_three_come_after_the_league_engine_s_in_the_ai_desk_s_list_and_nowhere_else():
    names = [t["name"] for t in agent.TOOLS]
    assert names[-5:] == ["get_ownership_trends", "get_injury_beneficiaries", "get_bench_points", "get_players",
                          "weigh_pickups"]
    assert agent.TOOLS[:len(agent._BASE)] == agent._BASE
    assert signals.SIGNAL_TOOL_NAMES <= agent.ALLOWED
    for allowed, listed in ((agent.CHECKIN_ALLOWED, agent.CHECKIN_TOOLS), (agent.DRAFT_ALLOWED, agent.DRAFT_TOOLS)):
        assert not (signals.SIGNAL_TOOL_NAMES & allowed)
        assert not (signals.SIGNAL_TOOL_NAMES & {t["name"] for t in listed})


def test_inputs_are_bounded():
    with pytest.raises(ValueError):
        signals.OwnershipTrendsInput(days=60)
    with pytest.raises(ValueError):
        signals.InjuryBeneficiariesInput(team="San Antonio")
    with pytest.raises(ValueError):
        signals.BenchPointsInput(team_id=22, week=0)
    assert signals.OwnershipTrendsInput().direction == "both"


# ---- roster % on player reads ---------------------------------------------------------------


def test_roster_fields_leave_out_what_is_unknown():
    pcts = {1641705: (99.9, 0.1), 7: (12.0, None)}
    assert signals.roster_fields(pcts, 1641705) == {"roster_pct": 99.9, "roster_pct_change": 0.1}
    assert signals.roster_fields(pcts, 7) == {"roster_pct": 12.0}
    assert signals.roster_fields(pcts, 8) == {} and signals.roster_fields(pcts, None) == {}


def test_a_failed_roster_read_is_no_fields(monkeypatch):
    async def broken(name, fn, *a):
        raise RuntimeError("db down")
    monkeypatch.setattr("db.base.run_db", broken)
    assert run(signals.roster_pcts([1641705])) == {}
    assert run(signals.roster_pcts([None])) == {}


def test_player_status_carries_his_roster_share(monkeypatch):
    from services.nba.player_service import PlayerService
    from services.nba import news_service
    from services.dime import prices as ai_prices

    async def status(pid, as_reported):
        return SimpleNamespace(data=None)

    async def nothing(*a, **k):
        return None

    async def pcts(ids):
        assert ids == [1641705]
        return {1641705: (99.9, -0.1)}
    monkeypatch.setattr(PlayerService, "get_player_status", staticmethod(status))
    monkeypatch.setattr(news_service, "verdict_for", nothing)
    monkeypatch.setattr(news_service, "latest_item", nothing)
    monkeypatch.setattr(ai_prices, "projection_note", nothing)
    monkeypatch.setattr(signals, "roster_pcts", pcts)

    body = json.loads(run(tools.run_tool("get_player_status", {"player_id": 1641705})).content)
    assert (body["roster_pct"], body["roster_pct_change"]) == (99.9, -0.1)


# ---- ownership trends -----------------------------------------------------------------------


def _trending(pid, name, now, was):
    return SimpleNamespace(player_id=pid, player_name=name, team="SAS", current_ownership=now,
                           previous_ownership=was, change=round(now - was, 1),
                           velocity=round((now - was) / was * 100, 1))


def test_trends_keep_the_direction_asked_for():
    data = SimpleNamespace(days=7, trending_up=[_trending(1641705, "Victor Wembanyama", 30.0, 10.0)],
                           trending_down=[_trending(7, "Other", 10.0, 20.0)])
    both = signals.trends(data, "both", MON)
    assert both["as_of"] == "2026-12-07" and both["days"] == 7
    assert both["rising"] == [{"player_id": 1641705, "name": "Victor Wembanyama", "team": "SAS", "roster_pct": 30.0,
                               "was": 10.0, "change": 20.0, "relative_change": 200.0}]
    assert both["falling"][0]["change"] == -10.0
    assert "falling" not in signals.trends(data, "rising", MON)
    assert "rising" not in signals.trends(data, "falling", None)


def test_a_failed_trend_read_is_a_tool_error(monkeypatch):
    from services.nba.ownership_service import OwnershipService

    async def failed(**k):
        return SimpleNamespace(data=None, message="Failed to fetch trending players")
    monkeypatch.setattr(OwnershipService, "get_trending", staticmethod(failed))
    out = run(tools.run_tool("get_ownership_trends", {}, allowed=agent.ALLOWED))
    assert out.is_error and "Failed to fetch trending players" in out.content


# ---- injury beneficiaries -------------------------------------------------------------------


def _candidate(nba_id, name, hurt_id, games=3):
    return SimpleNamespace(
        beneficiary=SimpleNamespace(player_id=9000 + nba_id, nba_player_id=nba_id, name=name, team="SAS",
                                    position="C", depth_rank=2, avg_min=22.0, avg_fpts=25.0, games_remaining=3,
                                    has_b2b=True),
        injured_player=SimpleNamespace(player_id=hurt_id, name=f"Hurt {hurt_id}", avg_min=32.0, status="Out",
                                       expected_return=date(2026, 12, 12)),
        signals=SimpleNamespace(depth_rank=2, projected_min_boost=9.5, opp_min_avg=30.0 if games else None,
                                opp_fpts_avg=36.0 if games else None, opp_game_count=games, breakout_score=71.2),
    )


def test_beneficiaries_name_who_they_fill_in_for_and_filter_by_either_player():
    data = SimpleNamespace(as_of_date=TUE, candidates=[_candidate(10, "Backup", 1641705), _candidate(11, "Next", 20, 0)])
    out = signals.beneficiaries(data, None, 10)
    first = out["candidates"][0]
    assert out["as_of"] == "2026-12-08" and out["found"] == 2
    assert first["player_id"] == 10 and "9010" not in json.dumps(out)              # no ESPN id
    assert first["fills_in_for"] == {"player_id": 1641705, "name": "Hurt 1641705", "status": "Out",
                                     "expected_return": "2026-12-12", "avg_min": 32.0}
    assert (first["rotation_rank"], first["avg_min"], first["minutes_boost"], first["projected_min"]) == (2, 22.0, 9.5, 31.5)
    assert "score" not in first and "when_he_sat" not in first                      # one number says how strong
    assert [c["player_id"] for c in signals.beneficiaries(data, 1641705, 10)["candidates"]] == [10]   # the absent one
    assert [c["player_id"] for c in signals.beneficiaries(data, 11, 10)["candidates"]] == [11]        # the beneficiary
    assert len(signals.beneficiaries(data, None, 1)["candidates"]) == 1


def test_a_player_filter_reads_every_candidate(monkeypatch):
    from services.numbers.breakout_service import BreakoutService
    seen = {}

    async def read(limit, team_filter):
        seen.update(limit=limit, team=team_filter)
        return SimpleNamespace(data=SimpleNamespace(as_of_date=TUE, candidates=[]), message="ok")
    monkeypatch.setattr(BreakoutService, "get_breakout_candidates", staticmethod(read))
    run(signals.get_injury_beneficiaries(signals.InjuryBeneficiariesInput(team="sas", player_id=5, limit=3)))
    assert seen == {"limit": signals.BENEFICIARIES_READ, "team": "SAS"}


# ---- the hindsight lineup -------------------------------------------------------------------


SLOTS = {PG: 1, SG: 1, UT: 1}


def test_a_bench_player_who_outscored_a_starter_is_points_left():
    day = bp.day_bench(MON, [
        seat(1, PG, 40.0), seat(2, SG, 10.0), seat(3, UT, 25.0),
        seat(4, BE, 30.0, name="Victor Wembanyama"), seat(5, BE, None),
    ], SLOTS)
    assert (day.counted, day.best, day.left) == (75.0, 95.0, 20.0)
    assert [s.espn_id for s in day.should_have_started] == [4]
    assert [s.espn_id for s in day.started_instead] == [2]


def test_a_tie_is_no_swap_and_an_unplayed_starter_is_not_blamed():
    tie = bp.day_bench(MON, [seat(1, PG, 20.0), seat(2, BE, 20.0)], {PG: 1})
    assert tie.left == 0 and tie.should_have_started == () and tie.started_instead == ()
    idle = bp.day_bench(MON, [seat(1, PG, None), seat(2, BE, 12.0)], {PG: 1})
    assert idle.left == 12.0 and [s.espn_id for s in idle.should_have_started] == [2]
    assert idle.started_instead == ()                                   # no game: nothing he did cost the day


def test_slots_ir_and_negative_lines():
    # A centre on the bench can't take the point guard's slot; IR is never seated
    day = bp.day_bench(MON, [seat(1, PG, 5.0), seat(2, BE, 50.0, eligible=(C, UT)), seat(3, IR, 60.0)], {PG: 1})
    assert day.left == 0
    # A starter who scored below zero: benching him (an empty slot) was worth it
    neg = bp.day_bench(MON, [seat(1, PG, -3.0)], {PG: 1})
    assert (neg.counted, neg.best, neg.left) == (-3.0, 0.0, 3.0) and [s.espn_id for s in neg.started_instead] == [1]


def test_a_day_s_slots_widen_to_what_it_held_and_settings_can_be_inferred():
    seats = [seat(1, UT, 10.0), seat(2, UT, 10.0)]
    assert bp.day_slot_counts({UT: 1}, seats) == {UT: 2}
    assert bp.inferred_slot_counts([[seat(1, PG, 1.0)], [seat(1, PG, 1.0), seat(2, UT, 1.0), seat(3, BE, 1.0)]]) \
        == {PG: 1, UT: 1}


def test_days_group_into_their_weeks():
    days = {MON: [seat(1, PG, 10.0), seat(2, BE, 20.0)], TUE: [seat(1, PG, 30.0), seat(2, BE, 5.0)]}
    team_days = [TeamDay(1, "Mine", MON, 9, 6, 10.0), TeamDay(1, "Mine", TUE, 10, 4, 30.0)]
    weeks = bp.weeks_of(days, team_days, {PG: 1}, None)
    assert [(w.period, w.counted, w.best, w.left) for w in weeks] == [(9, 10.0, 20.0, 10.0), (10, 30.0, 30.0, 0.0)]


# ---- get_bench_points -----------------------------------------------------------------------


def _season(slots_from_settings=True):
    w9 = bp.WeekBench(period=9, start=MON, end=date(2026, 12, 13),
                      days=[bp.day_bench(MON, [seat(101, PG, 10.0), seat(102, BE, 30.0, name="Victor Wembanyama")],
                                         {PG: 1})])
    w8 = bp.WeekBench(period=8, start=date(2026, 11, 30), end=date(2026, 12, 6),
                      days=[bp.day_bench(date(2026, 11, 30), [seat(101, PG, 20.0)], {PG: 1})])
    empty = bp.WeekBench(period=10, start=date(2026, 12, 14), end=date(2026, 12, 20))
    return bp.BenchSeason(weeks=[w8, w9, empty], nba_ids={101: 7, 102: 1641705},
                          slots_from_settings=slots_from_settings)


def test_bench_shows_the_season_by_week_and_the_newest_week_by_day():
    out = signals.bench(22, _season(), None)
    assert [w["week"] for w in out["weeks"]] == [8, 9]                    # a week with no stored day is left out
    assert out["season"] == {"counted": 30.0, "best": 50.0, "left_on_bench": 20.0}
    assert out["week"] == 9
    (mon,) = out["days"]
    assert mon["left_on_bench"] == 20.0
    assert mon["should_have_started"] == [{"player_id": 1641705, "name": "Victor Wembanyama", "points": 30.0,
                                           "slot": "BE"}]
    assert mon["started_instead"] == [{"player_id": 7, "name": "P101", "points": 10.0, "slot": "PG"}]
    assert "101" not in json.dumps(out["days"]).replace('"P101"', "")    # names stay; no ESPN id
    assert "note" not in out


def test_bench_shows_an_asked_week_and_refuses_one_not_stored():
    assert signals.bench(22, _season(), 8)["days"][0]["left_on_bench"] == 0.0
    with pytest.raises(AppError) as err:
        signals.bench(22, _season(), 3)
    assert "stored weeks are 8, 9" in str(err.value)
    assert "note" in signals.bench(22, _season(slots_from_settings=False), None)
    assert signals.bench(22, bp.BenchSeason(weeks=[], nba_ids={}, slots_from_settings=True), None)["weeks"] == []


def test_get_bench_points_checks_the_team_is_the_user_s(monkeypatch):
    async def owned(ctx, team_id):
        return SimpleNamespace(team_id=team_id), SimpleNamespace()

    async def season(team):
        assert team.team_id == 22
        return _season()
    monkeypatch.setattr(tools, "_owned", owned)
    monkeypatch.setattr(bp, "bench_season", season)
    out = run(tools.run_tool("get_bench_points", {"team_id": 22, "week": 9}, ctx=tools.ToolContext(user_id=42),
                             allowed=agent.ALLOWED))
    assert not out.is_error and json.loads(out.content)["week"] == 9
