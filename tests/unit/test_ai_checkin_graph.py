"""
The decision graph (services/dime/checkin_graph.py): which calls a board puts in front of a check-in,
which of them the numbers settle, what goes to Jev, and how the picks are held against Claude's.
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from services.dime import checkin_graph as graph
from services.dime.checkin_board import DROP_COLUMNS, ROSTER_COLUMNS
from services.dime.checkin_graph import ASKED, CHANGE, CLAUDE, DIFFERS, HOLD, JEV, SAME, Board
from services.dime.pickups import COLUMNS as PICKUP_COLUMNS
from services.dime.player_cards import GAME_COLUMNS, LINE_COLUMNS

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 24)
WEMBY, STARTER, BENCH, FREE, OTHER = 1641705, 102, 103, 201, 202
# Auto-lineup makes the fill, and its window is still to come at NOW (11 AM ET)
AUTO = {"runs": True, "applies": True, "window_et": {"opens_et": "17:30", "closes_et": "18:45"}, "wrote_today": []}
NAMES = {WEMBY: "Victor Wembanyama", STARTER: "Steady Starter", BENCH: "Bench Bat", FREE: "Free Guy", OTHER: "Other Guy"}


def who(pid: int) -> dict[str, Any]:
    return {"player_id": pid, "name": NAMES[pid]}


def row(pid: int, slot: str, tonight: Any, price: float, *, status: str | None = None, flags: tuple[str, ...] = (),
        eligible: str = "C") -> list[Any]:
    return [pid, NAMES[pid], "SAS", slot, eligible, price, [tonight, None], status, list(flags)]


def card(pid: int, price: float | None = None, last_10: float = 25.0, **kw: Any) -> dict[str, Any]:
    line = lambda name, games, fpts: [name, games, 30.0, fpts, *[1.0] * (len(LINE_COLUMNS) - 4)]
    game = ["2026-12-22", "vs DAL", 31, 28.0, *[1] * (len(GAME_COLUMNS) - 4)]
    return {**who(pid), "team": "SAS", "position": "C", "status": None, **({} if price is None else {"ros_per_game": price}),
            "lines": [line("season", 28, 25.0), line("last_10", 10, last_10), line("last_season", 70, 9.0)],
            "games": [game], **kw}


def pickup(pid: int, gain: float, drop: int | None = STARTER, per_game: float = 24.0) -> list[Any]:
    found = {"player_id": pid, "name": NAMES[pid], "per_game": per_game, "gain": gain, "drop": None if drop is None else who(drop)}
    return [found.get(c) for c in PICKUP_COLUMNS]


def board(*, cards: tuple[dict[str, Any], ...] = (), pickups: tuple[list[Any], ...] = (), named: tuple[int, ...] = (),
          roster: list[list[Any]] | None = None, tonight: dict[str, Any] | None = None, win_chance: float | None = 0.5,
          automations: dict[str, Any] | None = None, **parts: Any) -> Board:
    """A board with cards for `cards`, and for the starter and the bench player too."""
    held = {c["player_id"]: c for c in (card(STARTER), card(BENCH), *cards)}
    data = {
        "team_id": 23,
        "matchup": {"period": 9, "last_day": "2026-12-27", "win_chance": win_chance, "starts_left": {"you": 9, "opponent": 8},
                    "you": {"name": "My Team", "score": 100.0, "projected": 400.0},
                    "opponent": {"name": "Rival", "score": 90.0, "projected": 390.0}},
        "adds": {"used": 1, "limit": 7, "left": 6},
        "roster": {"expected_days": ["3 Thu 12-24", "4 Fri 12-25"], "columns": list(ROSTER_COLUMNS), "rows": roster or [
            row(WEMBY, "C", 58.0, 58.0), row(STARTER, "UT", 30.0, 23.0), row(BENCH, "BE", 32.0, 24.0)]},
        "tonight": {"fill": [], "to_ir": [], "unfilled": [], "swaps": [], **(tonight or {})},
        "pickups": {"open_roster_spots": 0, "columns": list(PICKUP_COLUMNS), "rows": list(pickups)},
        "drops": {"columns": list(DROP_COLUMNS), "rows": []},
        "automations": {"auto_lineup": AUTO, **(automations or {})},
        "news": [], "players": {"line_columns": list(LINE_COLUMNS), "game_columns": list(GAME_COLUMNS), "players": list(held.values())},
        **parts,
    }
    return Board({k: v for k, v in data.items() if v is not None}, NOW, named)


def forks(b: Board) -> dict[str, graph.Fork]:
    return {f.key: f for f in graph.forks(b)}


def swap(gain: float, start: int = BENCH, sit: int | None = STARTER) -> dict[str, Any]:
    return {"swaps": [{"start": who(start), **({"sit": who(sit)} if sit else {}), "slot": "UT", "gain": gain}]}


# ------------------------------- the lineup ------------------------------- #


@pytest.mark.parametrize("gain,pick", [(6.0, CHANGE), (3.0, CHANGE), (0.5, HOLD), (2.0, None)])
def test_a_swap_is_made_ignored_or_asked_about_by_its_share_of_the_starter_s_night(gain, pick):
    fork = forks(board(tonight=swap(gain)))[f"start:{BENCH}"]
    assert (fork.pick, fork.move) == (pick, {"start": BENCH, "sit": STARTER})
    assert fork.by == (JEV if pick is None else "code")


def test_a_close_call_whose_games_aren_t_on_the_board_is_claude_s():
    bare = {"players": {"line_columns": [], "game_columns": [], "players": [card(FREE, 23.3)]}}
    found = forks(board(tonight=swap(2.0), pickups=(pickup(FREE, 2.0),), **bare))
    assert {k: (f.pick, f.question) for k, f in found.items()} == {f"start:{BENCH}": (CLAUDE, None), "add": (CLAUDE, None)}
    assert forks(board(tonight=swap(6.0), **bare))[f"start:{BENCH}"].pick == CHANGE      # the numbers need no games


def test_an_empty_spot_is_filled_and_a_pinned_player_is_left_alone():
    assert forks(board(tonight=swap(4.0, sit=None)))[f"start:{BENCH}"].pick == CHANGE
    pinned = [row(STARTER, "UT", 20.0, 23.0, flags=("pinned",)), row(BENCH, "BE", 32.0, 24.0)]
    assert forks(board(roster=pinned, tonight=swap(12.0)))[f"start:{BENCH}"].pick == HOLD


@pytest.mark.parametrize("auto,call", [
    ({}, False), ({"applies": False}, True), ({"runs": False}, True),
    ({"window_et": {"opens_et": "09:30", "closes_et": "11:01"}}, False),
    ({"window_et": {"opens_et": "09:30", "closes_et": "10:45"}}, True),       # it closed without a write
    ({"wrote_today": [{"at": "09:40", "moves": 0, "status": "noop"}]}, True),   # a scratch since then
])
def test_the_fill_is_a_call_only_when_auto_lineup_isn_t_about_to_make_it(auto, call):
    fill = {"fill": [{**who(BENCH), "role": "start"}, {**who(STARTER), "role": "bench"}]}
    fork = forks(board(tonight=fill, automations={"auto_lineup": {**AUTO, **auto}})).get("fill")
    assert (fork is not None) == call and (fork is None or (fork.pick, fork.move) == (CHANGE, {"start": [BENCH]}))


def test_a_lineup_nobody_can_change_is_no_call():
    b = board(tonight={**swap(6.0), "to_ir": [{**who(WEMBY), "to_slot": "IR"}], "blocked": "ESPN has locked the league"})
    assert set(forks(b)) == {"add"}


def test_a_seat_on_ir_is_used():
    assert forks(board(tonight={"to_ir": [{**who(STARTER), "to_slot": "IR", "role": "shift"}]}))[f"ir:{STARTER}"].pick == CHANGE


@pytest.mark.parametrize("seat,status,flagged,found", [
    ("OUT", "OUT", "C/IR", {f"room:{STARTER}"}),
    ("OUT", "out (ours; ESPN says QUESTIONABLE)", "C/IR", {f"room:{STARTER}"}),
    ("OUT", "OUT", "C", set()),                                                 # ESPN won't have him there
    ("OUT", "QUESTIONABLE", "C/IR", set()),
    (None, None, "C", {f"back:{BENCH}"}),
    ("available (ours; ESPN says DAY_TO_DAY)", None, "C", {f"back:{BENCH}"}),
    ("DAY_TO_DAY", None, "C", set()),
])
def test_ir_with_no_seat_left_or_a_healthy_man_in_one_is_claude_s(seat, status, flagged, found):
    roster = [row(STARTER, "UT", "out", 23.0, status=status, eligible=flagged), row(BENCH, "IR", None, 24.0, status=seat)]
    ir = {k: f.pick for k, f in forks(board(roster=roster)).items() if k.split(":")[0] in ("ir", "room", "back")}
    assert ir == dict.fromkeys(found, CLAUDE)
    assert not {"ir", "room", "back"} & {k.split(":")[0] for k in forks(board(roster=roster, tonight={"blocked": "locked"}))}


def test_nobody_leaves_ir_for_a_man_with_a_seat_or_on_a_team_that_uses_none():
    out = row(STARTER, "UT", "out", 23.0, status="OUT", eligible="C/IR")
    assert not {"ir:102", "room:102"} & set(forks(board(roster=[out, row(BENCH, "BE", 32.0, 24.0)])))
    seated = board(roster=[out, row(BENCH, "IR", "out", 24.0, status="OUT")], tonight={"to_ir": [{**who(STARTER), "to_slot": "IR"}]})
    assert forks(seated)[f"ir:{STARTER}"].pick == CHANGE
    # Claude wouldn't give a player up for the seat this morning: one that has come free since is another question
    full = graph.forks(board(roster=[out, row(BENCH, "IR", "out", 24.0, status="OUT")]))
    seen = graph.looked_at(f.view() for f in full)
    assert graph.new_to_decide(full, seen, ()) == []
    assert [f.key for f in graph.new_to_decide(graph.forks(seated), seen, ())] == [f"ir:{STARTER}"]


# ------------------------------- adds ------------------------------- #


def test_a_clearly_better_season_price_is_added_by_the_week_or_by_price_once_the_week_is_decided():
    cards = (card(FREE, 26.0), card(OTHER, 30.0))
    options = (pickup(FREE, 12.0), pickup(OTHER, 7.0))
    fork = forks(board(cards=cards, pickups=options))["add"]
    assert (fork.pick, fork.move) == (CHANGE, {"add": FREE, "drop": STARTER})
    assert forks(board(cards=cards, pickups=options, win_chance=0.01))["add"].move["add"] == OTHER


@pytest.mark.parametrize("price,gain,win_chance,asked", [
    (23.3, 2.0, 0.5, True),        # level: his games decide
    (23.3, 0.6, 0.5, False),       # level, and nothing to gain
    (18.0, 9.0, 0.5, True),        # a worse player who could win the week
    (18.0, 9.0, 0.01, False),      # a week that is already decided
    (18.0, 3.0, 0.5, False),       # a worse player for little
])
def test_a_close_add_is_asked_about_only_when_something_speaks_for_it(price, gain, win_chance, asked):
    fork = forks(board(cards=(card(FREE, price),), pickups=(pickup(FREE, gain),), win_chance=win_chance))["add"]
    assert fork.pick == (None if asked else HOLD)


def test_adds_that_are_used_up_or_planned_are_no_question():
    best = {"cards": (card(FREE, 40.0),), "pickups": (pickup(FREE, 12.0),)}
    assert forks(board(**best, adds={"used": 7, "limit": 7, "left": 0}))["add"].why == "no adds left"
    assert forks(board(**best, automations={"you": {"adds_per_day": 2, "adds_today": 2}}))["add"].why == "today's adds are used"
    planned = {"pickups": [{"pickup_id": 5, "date": "2026-12-25", "add": who(FREE), "drop": who(STARTER)}]}
    assert forks(board(**best, automations=planned))["add"].pick == HOLD


def test_without_a_season_price_claude_is_asked_and_an_open_spot_costs_nobody():
    assert forks(board(pickups=(pickup(FREE, 12.0),)))["add"].pick == CLAUDE
    fork = forks(board(cards=(card(FREE, 12.0),), pickups=(pickup(FREE, 3.0, drop=None),)))["add"]
    assert (fork.pick, fork.move) == (CHANGE, {"add": FREE})


def test_a_drop_without_a_season_price_is_claude_s_and_not_called_planned():
    unpriced = [row(STARTER, "UT", 30.0, None), row(BENCH, "BE", 32.0, 24.0)]
    best = {"cards": (card(FREE, 40.0), card(OTHER, 26.0)), "roster": unpriced}
    fork = forks(board(**best, pickups=(pickup(FREE, 12.0),)))["add"]
    assert (fork.pick, fork.why) == (CLAUDE, "no season prices to weigh them by")
    # One that can be weighed is, and a planned one still doesn't count
    assert forks(board(**best, pickups=(pickup(FREE, 12.0), pickup(OTHER, 7.0, drop=BENCH))))["add"].move["add"] == OTHER
    planned = {"pickups": [{"pickup_id": 5, "date": "2026-12-25", "add": who(FREE), "drop": who(STARTER)}]}
    assert forks(board(**best, pickups=(pickup(FREE, 12.0),), automations=planned))["add"].pick == HOLD


# ------------------------------- plans in force ------------------------------- #


def test_a_planned_pickup_stands_until_something_is_said_about_its_players():
    plan = {"pickups": [{"pickup_id": 5, "date": "2026-12-25", "add": who(FREE), "drop": who(STARTER)}]}
    assert forks(board(automations=plan))["pickup:5"].pick == HOLD
    old, new = ({"news": {"published_at": (NOW - timedelta(hours=h)).isoformat(), "headline": "Free Guy: Out"}} for h in (60, 3))
    assert forks(board(automations=plan, cards=(card(FREE, **old),)))["pickup:5"].pick == HOLD
    fork = forks(board(automations=plan, cards=(card(FREE, **new),)))["pickup:5"]
    assert (fork.pick, fork.move) == (None, {"cancel": 5})
    told = board(automations=plan, news=[["Thu 09:00 ET", "espn", "Steady Starter, Bench Bat", "Starter back"]])
    assert forks(told)["pickup:5"].pick is None


def test_a_lane_is_looked_at_when_its_player_is_in_doubt():
    lanes = {"lanes": [{"lane_id": 3, "status": "active", "spot_holder": who(STARTER)},
                       {"lane_id": 4, "status": "paused", "spot_holder": who(BENCH)}]}
    assert {k: f.pick for k, f in forks(board(automations=lanes)).items() if k.startswith("lane")} == {"lane:3": HOLD}
    doubtful = [row(STARTER, "UT", 30.0, 23.0, status="DAY_TO_DAY")]
    assert forks(board(automations=lanes, roster=doubtful))["lane:3"].pick is None


def test_a_hold_goes_with_its_player_or_is_asked_about_through_its_last_day():
    def hold(**kw: Any) -> graph.Fork:
        h = {"hold_id": 9, "kind": "keep", "player": who(STARTER), "until": "2026-12-27", "reason": "Two games left", **kw}
        return forks(board(automations={"holds": [h]}))["hold:9"]
    assert hold(until="2026-12-24").pick is None                       # today is its last day, and it still holds
    assert hold(player=who(OTHER)).pick == CHANGE
    assert hold(kind="block", player=who(OTHER)).pick is None          # a block is on someone off the roster
    assert (hold().pick, hold().yes, hold().no) == (None, HOLD, CHANGE)
    said = hold(reason="Rival's streamers and my team name: MY TEAM. Rivalry week").facts["reason"]
    assert said == "the opponent's streamers and our team name: our team. Rivalry week"


def test_an_event_s_player_is_asked_about_when_he_is_in_doubt_and_not_on_ir():
    hurt = [row(STARTER, "UT", "out", 23.0, status="OUT"), row(BENCH, "IR", "out", 24.0, status="OUT"), row(WEMBY, "C", 58.0, 58.0)]
    found = forks(board(roster=hurt, named=(STARTER, BENCH, WEMBY, OTHER)))
    assert [k for k in found if k.startswith("out")] == [f"out:{STARTER}"]
    assert found[f"out:{STARTER}"].yes == CLAUDE


@pytest.mark.parametrize("calls,result,missed", [
    ([], SAME, []), ([{"add": FREE, "drop": STARTER}], DIFFERS, []), ([{"ir": [STARTER]}], DIFFERS, []),
    ([{"ir": [BENCH]}], SAME, [f"ir {BENCH}"]), ([{"drop": STARTER}], DIFFERS, []),
    ([{"drop": BENCH}], SAME, [f"drop {BENCH}"]),
])
def test_leaving_a_doubtful_player_is_held_against_whether_he_was_replaced(calls, result, missed):
    b = board(roster=[row(STARTER, "UT", "out", 23.0, status="OUT"), row(BENCH, "BE", 32.0, 24.0)], named=(STARTER,))
    found = graph.forks(b)
    graph.settle(found, {f"out_{STARTER}": {"type": "noul", "noul": 0.1}})
    results, others = graph.compare(found, calls, b)
    assert (results[f"out:{STARTER}"], others) == (result, missed)


def test_a_part_that_couldn_t_be_read_is_claude_s():
    b = board(pickups=(), unread=["pickups: call weigh_pickups", "news: call get_news"])
    assert (forks(b)["unread"].pick, forks(b)["unread"].why) == (CLAUDE, "pickups")
    empty = Board({"team_id": 23, "matchup": {"none": "No matchup this week"}}, NOW)
    assert graph.forks(empty) == []


def test_the_board_s_own_day_wins_over_the_check_in_s_start():
    late = datetime(2026, 12, 24, 7, 59, 50, tzinfo=timezone.utc)      # ten seconds before the day turns at 3 AM ET
    assert Board({"team_id": 23}, late).today == date(2026, 12, 23)
    assert Board({"team_id": 23, "today": "2026-12-24"}, late).today == TODAY


# ------------------------------- what is new ------------------------------- #


def test_a_question_is_new_until_claude_has_had_it_whoever_made_the_pick():
    morning = graph.forks(board(tonight=swap(6.0)))
    assert [f.key for f in graph.new_to_decide(morning, set(), ())] == [f"start:{BENCH}"]      # the add is a hold
    seen = graph.looked_at(f.view() for f in morning)
    # Dearer, and settled by Jev this time: still the same question. Another starter to sit is another
    later = graph.forks(board(tonight=swap(2.0)))
    graph.settle(later, {})
    assert later[0].pick == CLAUDE and graph.new_to_decide(later, seen, ()) == []
    assert [f.move for f in graph.new_to_decide(graph.forks(board(tonight=swap(6.0, sit=WEMBY))), seen, ())] == [
        {"start": BENCH, "sit": WEMBY}]


def test_what_was_a_hold_in_the_morning_is_new_when_it_no_longer_is():
    morning = graph.looked_at(f.view() for f in graph.forks(board(tonight=swap(0.5))))
    assert morning == set() and len(graph.new_to_decide(graph.forks(board(tonight=swap(6.0))), morning, ())) == 1


def test_a_question_that_names_no_move_is_always_new():
    unpriced = graph.Fork("add", "Add a free agent", pick=CLAUDE, why="no season prices to weigh them by")
    assert graph.new_to_decide([unpriced], graph.looked_at([unpriced.view()]), ()) == [unpriced]


def test_news_about_a_player_makes_his_question_new_again():
    out = [row(STARTER, "UT", "out", 23.0, status="OUT"), row(WEMBY, "C", 58.0, 58.0)]
    plans = {"holds": [{"hold_id": WEMBY, "kind": "pin", "player": who(OTHER)}]}        # its id is no player's
    b = board(roster=out, named=(STARTER,), automations=plans)
    found = graph.forks(b)
    graph.settle(found, {})             # is he out for long? Jev isn't sure, so it was Claude's in the morning too
    seen = graph.looked_at(f.view() for f in found)
    assert graph.new_to_decide(found, seen, ()) == []
    assert [f.key for f in graph.new_to_decide(found, seen, (STARTER,))] == [f"out:{STARTER}"]
    assert graph.new_to_decide(found, seen, (WEMBY,)) == []
    fill = graph.forks(board(tonight={"fill": [{**who(BENCH), "role": "start"}]}, automations={"auto_lineup": {}}))
    assert fill[0].about == {BENCH}


# ------------------------------- Jev ------------------------------- #


def test_one_request_asks_every_open_question_of_plain_facts_without_the_teams_names():
    b = board(tonight=swap(2.0), pickups=(pickup(FREE, 2.0),),
              cards=(card(FREE, 23.3, last_10=39.5), card(BENCH, 24.0), card(OTHER, 20.0)),
              news=[["Thu 09:00 ET", "espn", "Bench Bat", "Bat rests"]])
    state, questions = graph.request_of(b, graph.forks(b))
    assert set(questions) == {f"start_{BENCH}", "add"}
    assert all(q["type"] == "noul" and set(q["criteria"]) == {"true", "false"} for q in questions.values())
    assert set(state["players"]) == {"Bench Bat", "Steady Starter", "Free Guy"}        # not everyone with a card
    assert state["players"]["Free Guy"] == {
        "season_price": 23.3, "latest_games": [{"date": "2026-12-22", "min": 31, "fpts": 28.0}],
        "averages": {"season": {"games": 28, "min": 30.0, "fpts": 25.0}, "last_10": {"games": 10, "min": 30.0, "fpts": 39.5}}}
    assert state["players"]["Bench Bat"]["headlines"] == ["Bat rests"]
    assert state["calls"]["add"]["week_gain"] == 2.0 and state["calls"][f"start_{BENCH}"]["starter"] == "Steady Starter"
    assert state["matchup"]["you"] == {"score": 100.0, "projected": 400.0} and "My Team" not in str(state)


@pytest.mark.parametrize("answer,pick", [
    ({"type": "noul", "noul": 0.9}, CHANGE), ({"type": "noul", "noul": 0.1}, HOLD), ({"type": "noul", "noul": 0.5}, CLAUDE),
    ({"type": "refusal"}, CLAUDE), ({"type": "noul", "noul": "0.9"}, CLAUDE), ({"type": "noul", "noul": True}, CLAUDE), (None, CLAUDE),
])
def test_jev_settles_a_fork_only_when_it_is_sure(answer, pick):
    found = graph.forks(board(tonight=swap(2.0)))
    graph.settle(found, {} if answer is None else {f"start_{BENCH}": answer})
    assert {f.key: f.pick for f in found} == {f"start:{BENCH}": pick, "add": HOLD}


# ------------------------------- beside Claude ------------------------------- #


def decision(call: str = "change", area: str = "lineup", id: int = 1) -> Any:
    return SimpleNamespace(id=id, call=call, area=area)


def chip(kind: str, **kw: Any) -> Any:
    return SimpleNamespace(**{"kind": kind, "nba_date": TODAY, "action": None, "moves": None, "add_nba_id": None,
                              "drop_nba_id": None, **kw})


def move(pid: int, role: str, to: str) -> dict[str, Any]:
    return {"nba_player_id": pid, "role": role, "to_slot": to}


LINEUP = chip("lineup", moves=[move(BENCH, "start", "UT"), move(STARTER, "bench", "BE"), move(WEMBY, "shift", "PF")])


def test_the_check_in_s_changes_become_the_ids_they_move():
    calls = graph.calls_of([
        (decision("hold", id=1), None), (decision(id=2), LINEUP),
        (decision(id=3), chip("lineup", nba_date=date(2026, 12, 25), moves=[])),
        (decision(id=4), chip("transaction", add_nba_id=FREE, drop_nba_id=STARTER)),
        (decision(id=5), chip("cancel_pickup", action={"pickup_id": 5})),
        (decision(id=6), chip("lane", action={"op": "pause", "lane_id": 3})),
        (decision(id=7), chip("steer", action={"holds": [{"kind": "pin", "player": {"nba_player_id": WEMBY}}],
                                               "clear": [{"hold_id": 9}]})),
        (decision(id=8, area="streaming"), None), (decision(id=9), chip("transaction", drop_nba_id=BENCH))], TODAY)
    assert [{k: v for k, v in c.items() if k not in ("decision_id", "area")} for c in calls] == [
        {"start": [BENCH], "sit": [STARTER]}, {"other": ["lineup on 2026-12-25"]}, {"add": FREE, "drop": STARTER},
        {"cancel": 5}, {"lane": 3}, {"clear": [9], "other": [f"pin {WEMBY}"]}, {"other": ["streaming without a move"]},
        {"drop": BENCH}]


def test_each_pick_is_held_against_what_the_check_in_did():
    b = board(tonight=swap(6.0), cards=(card(FREE, 23.3),), pickups=(pickup(FREE, 0.6),))
    found = graph.forks(b)
    assert graph.compare(found, [], b) == ({f"start:{BENCH}": DIFFERS, "add": SAME}, [])
    calls = [{"start": [BENCH, WEMBY], "sit": [STARTER]}, {"add": OTHER, "drop": STARTER}, {"clear": [9], "other": ["pin 7"]}]
    assert graph.compare(found, calls, b) == (
        {f"start:{BENCH}": SAME, "add": DIFFERS}, [f"start {WEMBY}", "clear 9", "pin 7"])


@pytest.mark.parametrize("calls,result", [
    ([{"add": FREE, "drop": STARTER}], SAME), ([{"add": FREE, "drop": BENCH}], DIFFERS), ([{"add": FREE}], DIFFERS),
    ([{"add": OTHER, "drop": STARTER}], DIFFERS), ([], DIFFERS),
    ([{"add": OTHER, "drop": BENCH}, {"add": FREE, "drop": STARTER}], SAME),
])
def test_an_add_is_the_same_only_with_the_same_player_dropped(calls, result):
    b = board(cards=(card(FREE, 40.0),), pickups=(pickup(FREE, 12.0),))
    assert graph.compare(graph.forks(b), calls, b)[0] == {"add": result}


def test_an_add_into_an_open_spot_drops_nobody():
    b = board(cards=(card(FREE, 40.0),), pickups=(pickup(FREE, 12.0, drop=None),))
    assert graph.compare(graph.forks(b), [{"add": FREE}], b)[0] == {"add": SAME}


def test_a_swap_is_the_same_only_with_the_same_starter_sat():
    b = board(tonight=swap(6.0))
    assert graph.compare(graph.forks(b), [{"start": [BENCH], "sit": [WEMBY]}], b) == (
        {f"start:{BENCH}": DIFFERS, "add": SAME}, [f"sit {WEMBY}"])


def test_what_auto_lineup_fills_is_no_change_the_graph_missed():
    b = board(tonight={"fill": [{**who(BENCH), "role": "start"}, {**who(STARTER), "role": "bench"}]})
    assert graph.compare(graph.forks(b), [{"start": [BENCH], "sit": [STARTER]}], b)[1] == []


def test_a_starter_benched_for_nobody_is_a_change_the_graph_missed():
    b = board()
    assert graph.compare(graph.forks(b), [{"sit": [STARTER]}], b)[1] == [f"sit {STARTER}"]


def test_a_fork_left_to_claude_is_asked_whatever_the_check_in_did():
    b = board(tonight=swap(2.0))
    found = graph.forks(b)
    graph.settle(found, {})
    assert graph.compare(found, [{"start": [BENCH]}], b)[0][f"start:{BENCH}"] == ASKED
