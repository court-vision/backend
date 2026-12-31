"""`weigh_pickups` (services/dime/pickups.py): what it asks the features service, and how its answer is
laid out. The service itself is stood in for (tests/features_standin.py)."""

import asyncio
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from typestry import features

from cv_core.errors import AppError
from schemas.common import ApiStatus
from services.desks import week_desk
from services.dime import pickups
from tests.features_standin import whole

pytestmark = pytest.mark.unit

TEAM: Any = SimpleNamespace(team_id=23, user_id=42)
# ESPN ids on the service's side, NBA ids on the model's
WEMBY, BENCH, NEW, OTHER = 5104157, 4001, 4002, 4003
NBA = {WEMBY: 1641705, BENCH: 101, NEW: 102, OTHER: 103}


def a_week() -> week_desk.Week:
    days = [{"day_index": i, "date": date(2026, 12, 21 + i).isoformat(), "day_type": kind}
            for i, kind in enumerate(("past", "today", "future"))]
    roster = [{"player_id": pid, "nba_player_id": NBA[pid], "name": name}
              for pid, name in ((WEMBY, "Victor Wembanyama"), (BENCH, "Bench Guy"))]
    return week_desk.Week(body={"week": {"days": days, "matchup_period": 9}, "today_day": 1, "live": None,
                                "matchup": {"your_team": {"roster": roster}}, "boards": None, "verdicts": []},
                          read_at=0, history=[], boards_id="b")


def fa(pid: int, name: str, **kw: Any) -> dict[str, Any]:
    return {"player_id": pid, "nba_player_id": NBA[pid], "name": name, "team": "SAS",
            "valid_positions": ["PG", "SG", "G", "UT1", "UT2", "BE1", "IR"], **kw}


POOL = [fa(NEW, "New Guy"), fa(OTHER, "Other Guy", acquisition_status="waivers", waivers_until="Dec 24",
                              injury_status="DAY_TO_DAY")]


def gain(week: float, drop: int | None = BENCH) -> dict[str, Any]:
    return {"drop": drop, "week": week, "byDay": [0.0, 0.0, week]}


def row(pid: int, week: float | None, strip: tuple[str, ...] = ("none", "none", "open")) -> dict[str, Any]:
    return {"player": pid, "worth": {"value": 21.44, "live": True}, "strip": list(strip),
            "best": None if week is None else gain(week)}


def answer(*rows: dict[str, Any], **kw: Any) -> Any:
    return whole(features.PoolAnswer, {"room": 0, "open": [0, 2, 3], "rows": list(rows), **kw})


@pytest.fixture
def desk(monkeypatch):
    """The week and its free agents as read, and what the service was asked."""
    state = SimpleNamespace(week=a_week(), reads=[], asked=[], pools=[],
                            answers={"week": answer(row(NEW, 9.5), row(OTHER, -3.0)), "day": answer(row(OTHER, 2.0)),
                                     "replace": answer(row(NEW, 4.0)),
                                     "drops": answer(row(NEW, 9.5), drops=[gain(9.5), gain(-30.0, WEMBY)])})

    async def with_pool(team, read, ask=None, day=None):
        state.reads.append((read, day))
        if state.week is None:
            return week_desk.NoWeek(ApiStatus.SUCCESS, "No current matchup found")
        return week_desk.WithPool(state.week, None, week_desk.pool_of(POOL))

    async def weigh(week, facts, pool, ask, context):
        assert ask.choices.mode == "best" and context == {"team_id": 23, "caller": "weigh_pickups"}
        state.asked.append((ask.ask, ask.player, ask.day, ask.from_))
        state.pools.append([p["player_id"] for p in pool["rows"]])
        return SimpleNamespace(market=state.answers[ask.ask])
    monkeypatch.setattr(week_desk, "with_pool", with_pool)
    monkeypatch.setattr(week_desk, "weigh", weigh)
    state.weigh = lambda **kw: asyncio.run(pickups.weigh_pickups(TEAM, pickups.WeighPickupsInput(team_id=23, **kw)))
    return state


def test_the_week_s_best_free_agents_a_row_each(desk):
    out = desk.weigh()
    assert desk.reads == [("lineup", None)] and desk.asked == [("week", None, None, None)]
    assert out["days"] == ["1 Tue 12-22", "2 Wed 12-23"]           # the days left, by the index the tools take
    assert out["open_lineup_spots"] == [2, 3] and out["open_roster_spots"] == 0 and out["free_agents_weighed"] == 2
    first, second = (dict(zip(out["columns"], r)) for r in out["rows"])
    assert first == {"player_id": 102, "name": "New Guy", "team": "SAS", "positions": "PG/SG/G", "per_game": 21.4,
                     "plays": {"2": "open"}, "gain": 9.5, "gain_by_day": [0.0, 9.5],
                     "drop": {"player_id": 101, "name": "Bench Guy"}, "note": None}
    assert second["note"] == "on waivers until Dec 24; day_to_day" and second["gain"] == -3.0
    # No ESPN id reaches the model
    assert not any(str(pid) in str(out) for pid in (WEMBY, BENCH, NEW, OTHER))


def test_the_board_s_table_leaves_out_who_adds_nothing():
    market = answer(row(NEW, 9.5), row(OTHER, -3.0), row(777, 5.0), row(OTHER, None))
    kept = pickups.table(market, POOL, a_week(), only_gains=True)
    assert [r[1] for r in kept["rows"]] == ["New Guy"]
    assert len(pickups.table(market, POOL, a_week(), limit=1)["rows"]) == 1


def test_a_day_alone_searches_that_day_s_free_agents(desk):
    out = desk.weigh(day=2)
    assert desk.reads == [("lineup", 2)] and desk.asked == [("day", None, 2, None)]
    assert [r[1] for r in out["rows"]] == ["Other Guy"]


def test_a_free_agent_against_each_player_he_could_replace(desk):
    out = desk.weigh(add=102, day=2)
    assert sorted(desk.asked) == [("drops", NEW, None, 2), ("week", None, None, None)]
    assert desk.pools == [[NEW], [NEW]] and desk.reads == [("lineup", None)]
    assert [(r[1], r[6], r[8]["name"]) for r in out["rows"]] == [
        ("New Guy", 9.5, "Bench Guy"), ("New Guy", -30.0, "Victor Wembanyama")]


def test_a_drop_s_best_replacements_and_one_move(desk):
    desk.weigh(drop=101)
    desk.weigh(add=102, drop=101, day=2)
    # The day the move is made for goes to the service, not into the void
    assert desk.asked == [("replace", BENCH, None, None), ("replace", BENCH, None, 2)]
    assert desk.pools == [[NEW, OTHER], [NEW]]


@pytest.mark.parametrize("asked, words", [
    ({"add": 999}, "isn't among the 2 best free agents"), ({"drop": 999}, "on this roster"),
    ({"day": 0}, "1 Tue 12-22, 2 Wed 12-23"), ({"add": 102, "day": 9}, "isn't one of this matchup's days left")])
def test_a_player_or_a_day_that_isn_t_there_says_so(desk, asked, words):
    with pytest.raises(AppError) as err:
        desk.weigh(**asked)
    assert words in err.value.message and desk.asked == []


def test_a_team_with_no_matchup_has_nobody_to_weigh(desk):
    desk.week = None
    assert desk.weigh() == {"team_id": 23, "rows": [], "note": "No current matchup found"}


def test_the_input_is_bounded():
    for bad in ({"day": -1}, {"add": 0}, {"espn_id": 5}):
        with pytest.raises(ValidationError):
            pickups.WeighPickupsInput.model_validate({"team_id": 23, **bad})
