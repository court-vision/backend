"""`get_checkin_board` (services/dime/checkin_board.py): how a check-in's first reads are laid out in one,
and what happens to it when one of them fails. The features service and every read are stood in for."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from typestry import features

from schemas.common import ApiStatus, FantasyProvider
from services.desks import week_desk
from services.dime import agent
from services.dime import checkin_board as board
from services.leagues.lineup_planner import BENCH_SLOT_ID
from services.desks.matchup_service import MatchupService
from tests.features_standin import whole

pytestmark = pytest.mark.unit

TEAM: Any = SimpleNamespace(team_id=23, user_id=42, league=None)
NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
# ESPN id -> NBA id: the service speaks the first, the model the second
WEMBY, STAR, SCRUB, OUT = 11, 12, 13, 14
NBA = {WEMBY: 1641705, STAR: 102, SCRUB: 103, OUT: 104}
NAMES = {WEMBY: "Victor Wembanyama", STAR: "Bench Star", SCRUB: "Starting Scrub", OUT: "Out Guy"}
SEASON = {WEMBY: 58.04, STAR: 33.0, SCRUB: 12.5, OUT: 20.0}
CENTER, UTIL = 4, 11


def cell(state: str, value: float | None = None, **kw: Any) -> dict[str, Any]:
    return {"state": state, "value": value, **kw}


CELLS = {
    WEMBY: [cell("final", 61.0, counts=True), cell("upcoming", 58.0, tag="PLAYS"), cell("upcoming", 57.5)],
    STAR: [cell("final", 30.0), cell("upcoming", 33.2, tag="SITS"), cell("none")],
    SCRUB: [cell("dnp"), cell("upcoming", 12.0), cell("upcoming", 12.0, tag="BENCH")],
    OUT: [cell("none"), cell("out"), cell("out")],
}


def a_week() -> week_desk.Week:
    days = [{"day_index": i, "date": date(2026, 12, 21 + i).isoformat(), "day_type": kind}
            for i, kind in enumerate(("past", "today", "future"))]
    today = [{"player_id": pid, "nba_player_id": NBA[pid], "name": NAMES[pid], "lineup_slot_id": slot}
             for pid, slot in ((WEMBY, CENTER), (STAR, BENCH_SLOT_ID), (SCRUB, UTIL), (OUT, BENCH_SLOT_ID))]
    return week_desk.Week(body={"week": {"days": days, "matchup_period": 9}, "today_day": 1, "live": None,
                                "matchup": None, "boards": [None, {"players": today}, None], "verdicts": []},
                          read_at=0, history=[], boards_id="b")


def a_desk(**kw: Any) -> Any:
    side = lambda *points: [{"projected": p, "actual": a, "starts": s} for p, a, s in points]
    return whole(features.DeskView, {
        "source": {
            "period": 9, "format": "points", "todayIndex": 1, "you": {"name": "Mine"}, "opp": {"name": "Theirs"},
            "days": [{"index": i, "date": f"2026-12-{21 + i}"} for i in range(3)],
            "mine": [{"id": pid, "nbaId": NBA[pid], "name": NAMES[pid], "season": SEASON[pid], "team": "SAS",
                      "injury": "OUT" if pid == OUT else "ACTIVE"} for pid in CELLS],
            "pastLineups": {"you": [[[WEMBY, CENTER], [STAR, BENCH_SLOT_ID]], None, None], "opp": []}},
        "grid": {
            "rows": [{"playerId": pid, "slot": "BE", "cells": cells} for pid, cells in CELLS.items()],
            "you": side((61.0, 61.0, 1), (70.0, 0.0, 2), (69.5, 0.0, 2)),
            "opp": side((50.0, 50.0, 1), (64.25, 0.0, 2), (0.0, 0.0, 0)),
            "now": {"you": 61.0, "opp": 50.0}, "projected": {"you": 200.5, "opp": 114.3},
            "startsLeft": {"you": 4, "opp": 2}},
        "adds": {"used": 2, "total": 7, "room": 5, "scheduled": 0}, "addsFrom": 2,
        "moves": {"1": {str(STAR): [{"slot": UTIL, "with": SCRUB, "gain": 21.2}, {"slot": CENTER, "with": WEMBY, "gain": -24.8}],
                        str(OUT): [{"slot": UTIL, "with": SCRUB, "gain": 3.0}],
                        str(SCRUB): [{"slot": UTIL, "with": None, "gain": 9.0}]}},
        "roster": [{"id": WEMBY, "dropRefusal": "protected"}, {"id": STAR, "dropGain": -33.2},
                   {"id": SCRUB, "dropGain": -12.0}, {"id": OUT, "dropGain": 0.0}], **kw})


MARKET = whole(features.PoolAnswer, {"room": 0, "open": [0, 1, 2], "rows": [
    {"player": 21, "worth": {"value": 22.0}, "strip": ["none", "open", "open"],
     "best": {"drop": SCRUB, "week": 18.0, "byDay": [0.0, 10.0, 8.0]}}]})
POOL = [{"player_id": 21, "nba_player_id": 201, "name": "Free Guy", "team": "MEM", "valid_positions": ["C"]}]


@pytest.fixture
def week() -> board.WeekRead:
    return board.WeekRead(a_week(), a_desk(), MARKET, POOL)


def listed(pid: int, slot: str, **kw: Any) -> dict[str, Any]:
    return {"player_id": NBA[pid], "name": NAMES[pid], "team": "SAS", "slot": slot, "ros_per_game": SEASON[pid],
            "eligible_slots": ["C", "PF", "UT", "BE"], "injury": "ACTIVE", **kw}


LINEUP = {"players": [listed(WEMBY, "C", locked=True, protected=True), listed(STAR, "BE"), listed(SCRUB, "UT"),
                      listed(OUT, "BE", injury="DAY_TO_DAY", verdict="out")],
          "fill": {"moves": [], "unfilled": []}, "to_ir": [], "can_write": True, "write_blocked_reason": None}


def rows(part: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r[1] if "name" in part["columns"] else r[0]: dict(zip(part["columns"], r)) for r in part["rows"]}


class TestLayout:
    def test_the_score_the_adds_and_the_days_left(self, week):
        assert board.matchup_part(week) == {
            "period": 9, "scoring": "points", "last_day": "2026-12-23", "starts_left": {"you": 4, "opp": 2},
            "you": {"name": "Mine", "score": 61.0, "projected": 200.5},
            "opponent": {"name": "Theirs", "score": 50.0, "projected": 114.3}}
        assert board.adds_part(week) == {"used": 2, "limit": 7, "scheduled": 0, "left": 5,
                                         "note": "an add made now counts from day 2"}
        assert board.days_part(week)["rows"] == [["1 Tue 12-22", 70.0, 64.2, 2, 1, [["Bench Star", 33.2]]],
                                                 ["2 Wed 12-23", 69.5, 0.0, 2, 2, [["Starting Scrub", 12.0]]]]

    def test_unread_limits_leave_the_adds_out(self, week):
        assert board.adds_part(board.WeekRead(week.week, a_desk(adds=None), MARKET, POOL)) is None

    def test_a_roster_row_has_the_days_left_the_price_and_our_verdict(self, week):
        part = board.roster_part(week, LINEUP)
        found = rows(part)
        assert part["expected_days"] == ["1 Tue 12-22", "2 Wed 12-23"]
        assert found["Victor Wembanyama"] == {
            "player_id": 1641705, "name": "Victor Wembanyama", "team": "SAS", "slot": "C", "eligible": "C/PF",
            "ros_per_game": 58.0, "expected": [58.0, 57.5], "status": None, "flags": ["locked", "protected"]}
        assert found["Bench Star"]["expected"] == [33.2, None]
        assert found["Out Guy"]["expected"] == ["out", "out"]
        assert found["Out Guy"]["status"] == "out (ours; ESPN says DAY_TO_DAY)"

    def test_either_half_of_the_roster_stands_alone(self, week):
        alone = rows(board.roster_part(week, None))
        assert alone["Out Guy"]["status"] == "OUT" and alone["Bench Star"]["expected"] == [33.2, None]
        assert rows(board.roster_part(None, LINEUP))["Bench Star"]["expected"] == []
        assert board.roster_part(None, None) is None

    def test_tonight_s_swaps_use_each_player_once_and_only_from_the_bench(self, week):
        # The star's better trade takes the scrub's spot, so the out guy's is gone; a starter's own move isn't one
        assert board.swaps(week) == [{"start": {"player_id": 102, "name": "Bench Star"},
                                      "sit": {"player_id": 103, "name": "Starting Scrub"}, "slot": "UT", "gain": 21.2}]

    def test_a_player_the_fill_already_moves_is_in_no_swap(self, week):
        filled = {**LINEUP, "fill": {"moves": [{"player_id": 102, "name": "Bench Star", "from_slot": "BE",
                                                "to_slot": "UT", "note": None}], "unfilled": []}}
        part = board.tonight_part(week, filled)
        assert part["swaps"] == [{"start": {"player_id": 104, "name": "Out Guy"},
                                  "sit": {"player_id": 103, "name": "Starting Scrub"}, "slot": "UT", "gain": 3.0}]
        assert part["fill"] == [{"player_id": 102, "name": "Bench Star", "from_slot": "BE", "to_slot": "UT"}]
        assert "blocked" not in part
        stuck = board.tonight_part(week, {**LINEUP, "can_write": False, "write_blocked_reason": "No credentials"})
        assert stuck["blocked"] == "No credentials"

    def test_the_cheapest_drops_leave_out_whoever_can_t_go(self, week):
        assert board.drops_part(week)["rows"] == [[103, "Starting Scrub", 12.5, -12.0], [104, "Out Guy", 20.0, 0.0],
                                                  [102, "Bench Star", 33.0, -33.2]]

    def test_a_night_says_what_each_scored_and_whether_it_counted(self, week):
        part = board.night_part(week.desk, date(2026, 12, 21))
        assert (part["you"], part["opponent"]) == (61.0, 50.0)
        assert part["rows"] == [[1641705, "Victor Wembanyama", "C", 61.0, True, 58.0],
                                [102, "Bench Star", "BE", 30.0, False, 33.0],
                                [103, "Starting Scrub", None, "did not play", False, 12.5]]
        assert board.night_part(week.desk, date(2026, 12, 20)) is None            # another matchup's

    def test_who_gets_a_card(self, week):
        plan = {"pickups": [{"add": {"player_id": 7}}], "lanes": [{"spot_holder": {"player_id": 8}}, {}]}
        picks = {"columns": ["player_id", "drop"], "rows": [[201, {"player_id": 101}], [None, None], [203, {"player_id": 101}],
                                                            [204, None]]}
        # Whom the events name, the plans' players, the doubtful, the best adds with their drops, the cheapest drops; once each
        assert board.in_question([9, 8], week, LINEUP, plan, picks, board.drops_part(week)) == [9, 8, 7, 104, 201, 101, 203, 103]
        assert len(board.in_question(range(1, 40), None, None, None, None, None)) == board.CARDS

    def test_both_sides_of_a_close_swap_get_one(self, week):
        def swap(start, sit, gain):
            return {"start": {"player_id": start}, "gain": gain, **({"sit": {"player_id": sit}} if sit else {})}
        tonight = {"swaps": [swap(1, 2, 21.2), swap(3, 4, 4.9), swap(5, None, 3.0), swap(6, 7, 2.0), swap(8, 9, 0.5)]}
        assert board.in_question([], week, None, None, None, None, tonight) == [3, 4, 6, 7]


def test_the_automations_leave_out_what_the_board_has_elsewhere():
    found = {"team_id": 23, "today": "2026-12-22", "first_tip_et": "19:00", "late_scratch": [], "protected": [{"player_id": 1}],
             "auto_lineup": {"runs": True, "applies": True, "window": {"opens_et": "18:30"}, "today": None},
             "lanes": [{"lane_id": 3, "status": "active", "reason": None, "ends": "2026-12-23", "next_day": None,
                        "spot_holder": {"player_id": 102, "name": "Bench Star", "team": "SAS"},
                        "next_decision_at_et": "2026-12-23 02:00",
                        "plan": {"gain": 12.04, "adds": 1, "days": [
                            {"date": "2026-12-23", "holder": {"name": "Free Guy"}, "value": 22.04, "switch": True}]}}],
             "pickups": [], "holds": [{"hold_id": 1, "kind": "pin", "player": {"player_id": 102, "name": "Bench Star",
                                                                               "team": "SAS"}, "note": None}],
             "autopilot": {"acting_on": ["lineup"], "policy": {"adds_per_day": 2, "text": "a long rule"},
                           "your_adds_today": 0, "your_adds_this_matchup": 1, "recent_actions": []}, "notes": []}
    part = board.automations_part(found)
    assert part["lanes"] == [{"lane_id": 3, "status": "active", "ends": "2026-12-23",
                              "spot_holder": {"player_id": 102, "name": "Bench Star"}, "gain": 12.0, "adds": 1,
                              "next_decision_et": "2026-12-23 02:00", "plan": [["2026-12-23", "Free Guy", 22.0, "switch"]]}]
    assert part["you"] == {"acting_on": ["lineup"], "adds_per_day": 2, "adds_today": 0, "adds_this_matchup": 1}
    assert part["holds"] == [{"hold_id": 1, "kind": "pin", "player": {"player_id": 102, "name": "Bench Star"}}]
    assert "protected" not in part and "a long rule" not in str(part)


@pytest.fixture
def reads(monkeypatch, week):
    """Every part's read, answered; `state` changes what one does."""
    state = SimpleNamespace(week=week, fail=set(), slow=set(), since=[], carded=[], before=None, win_chance=board._win_chance)

    def stand_in(name, answer):
        async def go(*args, **kw):
            if name in state.fail:
                raise RuntimeError(f"{name} is down")
            if name in state.slow:
                await asyncio.sleep(5)
            return answer(*args, **kw) if callable(answer) else answer
        return go

    def cards(ids, **kw):
        state.carded.append(ids)
        return {"players": [{"player_id": pid} for pid in ids]}
    monkeypatch.setattr(board, "_week", stand_in("week", lambda team: state.week))
    monkeypatch.setattr(board.proposals, "get_lineup", stand_in("lineup", LINEUP))
    monkeypatch.setattr(board.automations, "get_automations", stand_in("automations", {
        "first_tip_et": "19:00", "late_scratch": [], "lanes": [], "pickups": [], "holds": [], "notes": [],
        "auto_lineup": {"runs": True, "applies": True, "window": None, "today": None}}))
    monkeypatch.setattr(board, "_notes", stand_in("notes", [{"note_id": 1, "text": "Stream guards"}]))
    monkeypatch.setattr(board, "_decisions", stand_in("decisions", lambda u, t, since: state.since.append(since) or []))
    monkeypatch.setattr(board, "_win_chance", stand_in("win_chance", {"win_chance": 0.8}))
    monkeypatch.setattr(board, "_moves", stand_in("moves", [{"date": "2026-12-20"}]))
    monkeypatch.setattr(board, "_news", stand_in("news", lambda ids, now: [["Tue 09:00 ET", "Wemby", len(ids)]]))
    monkeypatch.setattr(board.player_cards, "cards", stand_in("players", cards))
    monkeypatch.setattr(board.week_desk, "finished_before", stand_in("before", lambda team, w: state.before))
    monkeypatch.setattr(board, "PART_TIMEOUT_S", 0.05)

    def read(*, provider=FantasyProvider.ESPN, **kw):
        league: Any = SimpleNamespace(provider=provider)
        return asyncio.run(board.read(TEAM, league, 42, board.CheckinBoardInput(team_id=23, **kw), now=NOW))
    state.read = read
    return state


class TestRead:
    def test_a_morning_s_board_has_every_part_and_nothing_behind_it(self, reads):
        out = reads.read()
        assert list(out) == ["team_id", "today", "matchup", "adds", "days", "roster", "tonight", "pickups", "drops", "automations",
                             "news", "players", "decisions", "notes"]
        assert out["matchup"]["win_chance"] == 0.8 and out["pickups"]["rows"][0][1] == "Free Guy"
        assert reads.since == [None] and reads.carded == [[104, 201, 103]]

    def test_the_lineup_and_the_win_chance_are_drawn_from_our_copy(self, reads, monkeypatch):
        ours, given = object(), {}

        async def read(team):
            assert team is TEAM
            return ours

        async def lineup(team, league_info, args, league_now):
            given["lineup"] = league_now
            return LINEUP

        async def matchup(user_id, team_id, window, *, league_now):
            given["win_chance"] = league_now
            return SimpleNamespace(data=None)
        monkeypatch.setattr(board.league_reader, "read", read)
        monkeypatch.setattr(board.proposals, "get_lineup", lineup)
        monkeypatch.setattr(MatchupService, "get_matchup_by_team_id", matchup)
        monkeypatch.setattr(board, "_win_chance", reads.win_chance)
        assert "win_chance" not in reads.read()["matchup"]
        assert given == {"lineup": ours, "win_chance": ours}

    def test_a_copy_that_hangs_holds_up_only_what_is_drawn_from_it(self, reads, monkeypatch):
        async def hangs(team):
            await asyncio.sleep(5)
        monkeypatch.setattr(board.league_reader, "read", hangs)
        monkeypatch.setattr(board, "_win_chance", reads.win_chance)
        out = reads.read()
        assert [line.split(":")[0] for line in out["unread"]] == ["lineup", "win_chance"]
        assert out["notes"] and out["days"] and out["matchup"]["period"] == 9

    def test_a_night_adds_the_day_it_follows_up_on(self, reads):
        out = reads.read(night=date(2026, 12, 21), calls_since=date(2026, 12, 21), players=[102])
        assert out["night"]["date"] == "2026-12-21" and out["moves"] == [{"date": "2026-12-20"}]
        assert reads.since == [date(2026, 12, 21)] and reads.carded[0][0] == 102

    def test_a_matchup_s_first_morning_looks_back_into_the_one_before(self, reads, monkeypatch):
        async def draw(week, facts, ask, *args):
            assert facts is week_desk.FINISHED
            before = a_desk()
            for day in before["source"]["days"]:
                day["date"] = (date.fromisoformat(day["date"]) - timedelta(days=1)).isoformat()
            return SimpleNamespace(desk=before)
        monkeypatch.setattr(board.week_desk, "draw", draw)
        assert "night" not in reads.read(night=date(2026, 12, 20))                 # no matchup before this one
        reads.before = a_week()
        assert reads.read(night=date(2026, 12, 20))["night"]["date"] == "2026-12-20"

    def test_a_part_that_fails_or_hangs_is_named_and_costs_no_other(self, reads):
        reads.fail, reads.slow = {"week"}, {"news"}
        out = reads.read()
        assert out["unread"] == ["week: call get_matchup, get_lineup by day, get_add_limits and weigh_pickups",
                                 "news: call get_news"]
        assert out["matchup"] == {"win_chance": 0.8} and not {"days", "pickups", "drops", "news"} & out.keys()
        # The lineup still has the roster and the fill, and its doubtful still get their cards
        assert rows(out["roster"])["Out Guy"]["slot"] == "BE" and "swaps" not in out["tonight"]
        assert reads.carded == [[104]]

    def test_free_agents_that_can_t_be_read_are_not_none_worth_adding(self, reads, week):
        none = whole(features.PoolAnswer, {"room": 0, "open": [0, 1, 2], "rows": []})
        reads.week = board.WeekRead(week.week, week.desk, none, [], RuntimeError("the search is down"))
        out = reads.read()
        assert out["unread"] == ["pickups: call weigh_pickups"] and "pickups" not in out
        assert out["matchup"]["period"] == 9 and out["drops"] and out["days"]           # the week is all there
        reads.week = board.WeekRead(week.week, week.desk, none, [])                     # read, and nobody helps
        out = reads.read()
        assert "unread" not in out and out["pickups"]["rows"] == []

    def test_add_limits_that_can_t_be_read_are_named_where_a_league_has_them(self, reads, week):
        reads.week = board.WeekRead(week.week, a_desk(adds=None), MARKET, POOL)
        out = reads.read()
        assert out["unread"] == ["adds: call get_add_limits"] and "adds" not in out
        assert "unread" not in reads.read(provider=FantasyProvider.YAHOO)

    def test_a_check_in_has_the_tool_each_missing_part_sends_it_to(self):
        names = {t["name"] for t in agent.CHECKIN_TOOLS}
        for part, words in board.INSTEAD.items():
            sent_to = names & set(words.replace(",", " ").split())
            assert sent_to and sent_to <= agent.CHECKIN_RUN_ALLOWED, part

    def test_a_bye_says_so_and_misses_nothing(self, reads):
        reads.week, reads.fail = week_desk.NoWeek(ApiStatus.SUCCESS, "No current matchup found"), {"win_chance"}
        out = reads.read(night=date(2026, 12, 21))
        assert out["matchup"] == {"none": "No current matchup found"}
        assert "unread" not in out and "night" not in out and out["notes"]

    def test_every_part_that_can_go_unread_says_what_to_call(self, reads):
        reads.fail = {"week", "lineup", "automations", "notes", "decisions", "win_chance", "moves", "news", "players"}
        out = reads.read(night=date(2026, 12, 21), players=[102])
        assert {line.split(":")[0] for line in out["unread"]} == reads.fail - {"news"}     # nobody to read news about
        assert set(out) == {"team_id", "today", "unread"}


def test_its_input_is_bounded():
    with pytest.raises(ValueError):
        board.CheckinBoardInput(team_id=23, players=list(range(1, 20)))
    with pytest.raises(ValueError):
        board.CheckinBoardInput.model_validate({"team_id": 23, "kind": "night"})
