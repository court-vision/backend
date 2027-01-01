"""
Dime in the Draft desk (the Dime autopilot plan, step 7): the numbers a pick note shows
beside Dime's words, the briefs each note starts from, which rooms Dime can hold the
user's seat in, the recap tool's read of a graded draft, the tool lists (the draft tools
only in a draft note's conversation, the recap everywhere, appended last), the room
chat's read of the room, and the switch. The rows, the claims and the seat run against the real schema in
tests/integration/test_dime_draft_integration.py.
"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from cv_core.errors import ConflictError, ServiceUnavailableError
from core.settings import settings
from services.dime import agent, draft, tools

pytestmark = [pytest.mark.unit]


def run(coro):
    return asyncio.run(coro)


def _room(**kw):
    base = dict(session_id=7, user_id=42, team_id=23, league_id=1, league=None, kind="mock", status="active",
                draft_type="snake", pick_order=(11, 12, 13, 14), my_slot=3, rounds=13, punts=(),
                scoring_format=None, espn_league_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _detail(**kw):
    base = dict(name="Atlas mock", kind="mock", status="active", scoring_format="categories", league_size=4,
                rounds=13, my_slot=3, my_next_pick=11, picks_until_my_turn=0, pick_count=10, total_picks=52,
                draft_type="snake", picks=[])
    base.update(kw)
    return SimpleNamespace(**base)


def _board(**kw):
    rec = {"player_id": 1, "name": "Victor Wembanyama", "position": "C", "team": "SAS", "score": 48.2,
           "vorp": 40.1, "season_value": 61.0, "value": 0.9, "availability": "gone", "injury": None, "adp": 2.1,
           "cv_rank": 1, "market_rank": 2, "reason": "Best value left",
           "components": [{"key": "vorp", "label": "Value over replacement", "value": 40.1, "in_score": True,
                           "detail": None}]}
    second = {**rec, "player_id": 2, "name": "Tyrese Haliburton", "position": "PG", "team": "IND", "score": 41.0,
              "availability": "likely", "adp": 14.0, "reason": "Assists"}
    base = {
        "room_id": 7, "picks_made": 10, "my_next_pick": 11, "picks_until_my_turn": 0, "punts": ["ft_pct"],
        "recommendations": [rec, second, {**second, "player_id": 3, "name": "Third"},
                            {**second, "player_id": 4, "name": "Fourth"}],
        "best_available": [
            {"board_rank": 1, "player_id": 1, "name": "Victor Wembanyama", "positions": "C", "adp": 2.1,
             "availability": "gone"},
            {"board_rank": 2, "player_id": 2, "name": "Tyrese Haliburton", "positions": "PG", "adp": 14.0,
             "availability": "likely"},
            {"board_rank": 3, "player_id": 5, "name": "Mikal Bridges", "positions": "SF", "adp": 9.0,
             "availability": "gone"},
        ],
        "roster": [{"player_id": 9, "name": "Jalen Brunson", "team": "NYK", "position": "PG", "value": 0.7}],
        "category_need": [
            {"category": "blk", "label": "BLK", "need": 1.4, "punted": False, "my_rank": 4, "of": 4},
            {"category": "ft_pct", "label": "FT%", "need": 2.0, "punted": True, "my_rank": 4, "of": 4},
            {"category": "reb", "label": "REB", "need": 0.6, "punted": False, "my_rank": 3, "of": 4},
        ],
    }
    base.update(kw)
    return base


# ------------------------------- facts ------------------------------- #


class TestFacts:
    def test_gone_is_about_the_next_pick_the_one_on_the_clock_included(self):
        facts = draft.facts_of(_board())
        assert facts["on_clock"] is True and facts["pick"] == 11 and facts["gone_before"] == 11
        assert [t["name"] for t in facts["top"]] == ["Victor Wembanyama", "Tyrese Haliburton", "Third"]
        assert facts["top"][0]["score"] == 48.2 and facts["top"][0]["availability"] == "gone"
        assert [g["name"] for g in facts["gone"]] == ["Victor Wembanyama", "Mikal Bridges"]
        assert facts["punts"] == ["ft_pct"] and facts["roster"] == 1

    def test_before_the_pick_gone_is_about_the_pick_itself(self):
        facts = draft.facts_of(_board(picks_until_my_turn=2))
        assert facts["on_clock"] is False and facts["gone_before"] == 11 and facts["picks_until"] == 2

    def test_needs_are_the_weakest_categories_left_out_of_the_punts(self):
        facts = draft.facts_of(_board())
        assert [n["category"] for n in facts["needs"]] == ["blk", "reb"]

    def test_an_empty_board_has_nothing_to_show(self):
        facts = draft.facts_of({"recommendations": [], "best_available": []})
        assert facts["top"] == [] and facts["gone"] == [] and facts["needs"] == [] and facts["roster"] == 0


class TestFollowingPick:
    def test_a_snake_s_next_turn_comes_back_from_the_turn(self):
        # Seat 3 of 4: picks 3, 6, 11, 14 ...
        assert draft.following_pick(_detail(my_next_pick=11)) == 14
        assert draft.following_pick(_detail(my_next_pick=6)) == 11

    def test_none_without_a_turn_or_past_the_last_one(self):
        assert draft.following_pick(_detail(my_next_pick=None)) is None
        assert draft.following_pick(_detail(my_next_pick=51, total_picks=52)) is None


# ------------------------------- briefs ------------------------------- #


class TestBriefs:
    def test_dime_s_pick_carries_the_board_and_asks_for_one_player_and_one_line(self):
        plan = SimpleNamespace(plan="Punt FT%, bigs early", punts=["ft_pct"])
        text = draft.brief(draft.PICK, _room(), _detail(), board=_board(), plan=plan, for_pick=11, following=14)
        assert text.startswith('[Your pick for room_id 7 ("Atlas mock"): a mock draft, categories scoring, 4 teams')
        assert "pick #11 (round 3) is now: the user is on the clock" in text
        assert "the user makes the pick" in text and "recommend_pick once" in text
        assert "The user's pick after this one is #14" in text
        # The room no longer asks for a plan, so the pick reads none
        assert "plan" not in text.split("cite these numbers")[0].lower()
        board = json.loads(text.split("cite these numbers):\n", 1)[1].split("\n\n", 1)[0])
        assert board["recommendations"][0]["name"] == "Victor Wembanyama"
        assert board["recommendations"][0]["components"] == [
            {"label": "Value over replacement", "value": 40.1, "in_score": True}]
        assert board["category_need"][0]["category"] == "blk"
        assert "draft_pick" not in text
        # Before the season the crowd's ADP says who is still there by then
        assert "a player whose adp is well after #14" in text
        # The user's last pick has no pick after it
        assert "It is the user's last pick." in draft.brief(draft.PICK, _room(), _detail(), board=_board(),
                                                            for_pick=11)

    def test_a_note_in_season_says_what_the_board_s_numbers_carry(self):
        board = _board(in_season={"games_from": "2026-11-15", "prior_games": 10, "adp_as_of": "2026-10-31"})
        for seat in (False, True):
            text = draft.brief(draft.PICK, _room(), _detail(), board=board, seat=seat, for_pick=11, following=14)
            assert "This draft is held during the season" in text
            assert "count only the games from 2026-11-15 on" in text and "playbook's draft rules" in text
            # ADP is October's: ESPN's rank this morning says who is still there at the next pick
            assert "don't time a pick by it" in text and "a player whose market_rank is well after #14" in text
            carried = json.loads(text.split("cite these numbers):\n", 1)[1].split("\n\n", 1)[0])
            assert carried["in_season"]["games_from"] == "2026-11-15"
        # Before the season the brief says nothing of it
        text = draft.brief(draft.PICK, _room(), _detail(), board=_board(), for_pick=11)
        assert "during the season" not in text

    def test_a_note_on_the_live_projection_says_what_it_prices(self):
        board = _board(in_season={"games_from": "2026-11-16", "prior_games": 10, "adp_as_of": "2026-10-31",
                                  "model": "three-part-1", "live_as_of": "2026-11-16"})
        text = draft.brief(draft.PICK, _room(), _detail(), board=board, for_pick=11)
        assert "This draft is held during the season" in text
        assert "live projection of 2026-11-16" in text and "the gap to a replacement" in text
        assert "the games he is expected to play from 2026-11-16 on" in text
        assert "blend this season's games" not in text

    def test_a_note_in_season_carries_the_moves_the_reasons_and_the_age_of_espns_rank(self):
        board = _board(in_season={"games_from": "2026-11-23", "prior_games": 10, "adp_as_of": "2026-10-31",
                                  "model": "three-part-1", "live_as_of": "2026-11-23",
                                  "moves": {"board": "points", "as_of": "2026-11-23",
                                            "move_1d_since": "2026-11-22", "move_7d_since": "2026-11-16"},
                                  "espn_ranks_as_of": "2026-11-23"})
        board["recommendations"][0].update(move_7d=6, rank_reason="Out until about Dec 8",
                                           espn_rank_since="2026-11-17", espn_rank_since_or_earlier=True)
        text = draft.brief(draft.PICK, _room(), _detail(), board=board, for_pick=11)
        assert "places a player gained on Court Vision's standard points board" in text
        assert "market_rank is ESPN's rank of 2026-11-23" in text and "playbook's draft rules" in text
        assert "availability goes by it" in text
        carried = json.loads(text.split("cite these numbers):\n", 1)[1].split("\n\n", 1)[0])
        first, second = carried["recommendations"][:2]
        assert (first["move_7d"], first["rank_reason"], first["espn_rank_since"]) == (
            6, "Out until about Dec 8", "2026-11-17")
        assert first["espn_rank_since_or_earlier"] is True
        # A player with none of it carries none of the keys
        assert "move_7d" not in second and "rank_reason" not in second
        facts = draft.facts_of(board)
        assert facts["top"][0]["rank_reason"] == "Out until about Dec 8" and "move_7d" not in facts["top"][1]
        # With nothing stored the brief says nothing of either
        plain = _board(in_season={"games_from": "2026-11-23", "prior_games": 10, "adp_as_of": "2026-10-31"})
        text = draft.brief(draft.PICK, _room(), _detail(), board=plain, for_pick=11)
        assert "standard points board" not in text and "espn_rank_since" not in text

    def test_holding_the_seat_in_an_espn_draft_the_choice_is_the_pick(self):
        plan = SimpleNamespace(plan="Punt FT%, bigs early", punts=["ft_pct"])
        room = _room(kind="live", espn_league_id=999)
        text = draft.brief(draft.PICK, room, _detail(), board=_board(), plan=plan, for_pick=11, holds=True)
        assert "drafted for them as soon as they are on the clock, and it can't be undone" in text
        assert "the user makes the pick" not in text and "recommend_pick once" in text
        assert "Punt FT%, bigs early" in text and "draft_pick" not in text
        assert "the user makes the pick" in draft.brief(draft.PICK, room, _detail(), board=_board(), for_pick=11)

    def test_a_pick_note_ahead_of_the_pick_says_how_far(self):
        text = draft.brief(draft.PICK, _room(), _detail(), board=_board(picks_until_my_turn=2), for_pick=11)
        assert "is in 2 picks" in text and "No plan is set for this room." not in text

    def test_the_seat_s_brief_hands_it_the_pick(self):
        text = draft.brief(draft.PICK, _room(), _detail(), board=_board(), seat=True, for_pick=11)
        assert text.startswith("[You hold the user's seat in room_id 7")
        assert "draft_pick once" in text and "nothing here reaches ESPN" in text

    def test_a_plan_in_a_mock_stays_in_the_room_and_a_real_one_is_saved(self):
        mock = draft.brief(draft.PLAN, _room(), _detail())
        assert "set_draft_plan once" in mock and "stays in the room" in mock
        assert "recall your notes on team_id 23" in mock
        live = draft.brief(draft.PLAN, _room(kind="live"), _detail(kind="live"))
        assert "saved to the team's notes" in live
        bare = draft.brief(draft.PLAN, _room(team_id=None), _detail())
        assert "no team (a room with generic settings)" in bare and "earlier drafts" in bare

    def test_a_recap_in_a_real_draft_writes_the_season_s_start_and_habits(self):
        live = draft.brief(draft.RECAP, _room(kind="live"), _detail(kind="live"))
        assert "get_draft_recap for the room" in live and "opponent note" in live and "plan note" in live
        mock = draft.brief(draft.RECAP, _room(), _detail())
        assert "This is a mock" in mock and "opponent note" not in mock

    def test_with_memory_off_nothing_is_recalled_or_saved(self):
        plan = draft.brief(draft.PLAN, _room(kind="live"), _detail(kind="live"), memory=False)
        assert "recall" not in plan and "saved to the team's notes" not in plan
        assert "stays in the room (memory is off" in plan and "set_draft_plan once" in plan
        for room, detail in ((_room(kind="live"), _detail(kind="live")), (_room(), _detail())):
            recap = draft.brief(draft.RECAP, room, detail, memory=False)
            assert "recall" not in recap and "remember" not in recap and "nothing is saved" in recap

    def test_titles_name_the_room_and_the_note(self):
        assert draft.title_of(draft.PLAN, _detail()) == "Dime · Atlas mock · plan"
        assert draft.title_of(draft.PICK, _detail(name=None), for_pick=11) == "Dime · Mock draft · pick 11"
        assert draft.title_of(draft.PICK, _detail(), for_pick=11, seat=True) == "Dime · Atlas mock · took pick 11"


# ------------------------------- the seat ------------------------------- #


class TestSeatable:
    @pytest.mark.parametrize("change", [
        {},                                              # a mock following nothing
        {"kind": "live", "espn_league_id": 999},         # a league's own draft
        {"espn_league_id": 999},                         # a mock that follows an ESPN lobby
    ])
    def test_a_mock_and_a_room_that_follows_espn_are_draftable(self, change):
        assert draft.seatable(_room(**change)) is None

    def test_nothing_is_simulated_in_a_room_that_follows_espn(self):
        assert draft._simulated_seat_blocker(_room()) is None
        assert "follows an ESPN draft" in draft._simulated_seat_blocker(_room(espn_league_id=999))
        assert "finished" in draft._simulated_seat_blocker(_room(status="completed"))

    @pytest.mark.parametrize("change, words", [
        ({"kind": "manual"}, "in a mock, or in a room that follows your ESPN draft"),
        ({"kind": "import", "espn_league_id": 999}, "in a mock, or in a room that follows your ESPN draft"),
        ({"kind": "live"}, "which draft to follow"),
        ({"kind": "live", "espn_league_id": 999, "pick_order": ()}, "the draft order comes from there"),
        ({"status": "completed"}, "finished"),
        ({"draft_type": "auction"}, "snake rooms only"),
        ({"rounds": None}, "pick order and rounds"),
        ({"pick_order": ()}, "pick order and rounds"),
        ({"my_slot": None}, "Set your seat"),
        ({"kind": "live", "espn_league_id": 999, "my_slot": None}, "which says which seat is yours"),
    ])
    def test_every_other_room_says_why(self, change, words):
        assert words in draft.seatable(_room(**change))


# ------------------------------- the recap ------------------------------- #


def _pick(n, slot, adp, *, by_me=False, source="mock", vos=0.0, rank=None):
    return SimpleNamespace(overall_pick=n, round=(n - 1) // 4 + 1, slot=slot, by_me=by_me, source=source,
                           player_id=100 + n, player_name=f"P{n}", adp=adp, market_rank=rank,
                           surplus_market=(adp - n) if adp is not None else None, value_over_slot=vos)


class TestRecap:
    def _recap(self, *, categories=True):
        picks = [_pick(1, 1, 1.0), _pick(2, 2, 15.0), _pick(3, 3, 3.0, by_me=True, source="dime", vos=1.5),
                 _pick(4, 4, 4.0), _pick(5, 4, 30.0), _pick(6, 3, 6.0, by_me=True, vos=-0.4),
                 _pick(7, 2, 2.0), _pick(8, 1, None)]
        seats = [SimpleNamespace(slot=s, espn_team_id=None, is_me=s == 3, picks=2, grade="ABCD"[s - 1],
                                 position=float(s), value_over_slot=2.0 - s) for s in (1, 2, 3, 4)]
        cats = [SimpleNamespace(key=k, label=k.upper(), rank=r) for k, r in (("pts", 1), ("reb", 3), ("blk", 2),
                                                                              ("ft_pct", 4))]
        standings = [SimpleNamespace(slot=s, categories=cats if categories else [], roto_rank=float(s),
                                     season_value=None if categories else 900.0 - s, value_rank=float(s))
                     for s in (1, 2, 3, 4)]
        meta = SimpleNamespace(format="categories" if categories else "points", complete=False, picks_made=8,
                               my_slot=3, graded_by="value_over_slot", espn_ranks_as_of=None)
        return SimpleNamespace(data=picks, seats=seats, standings=standings, meta=meta, message="")

    def test_each_seat_says_how_far_it_reached_ahead_of_adp(self):
        out = draft.recap_of(self._recap(), league_team_ids=(11, 12, 13, 14))
        by = {s["slot"]: s for s in out["seats"]}
        # Seat 2 took ADP 15 at 2 (13 picks ahead of ADP: a reach) and ADP 2 at 7 (5 after it, short of
        # a steal): it went 4 ahead on average
        assert by[2]["reach"] == 4.0 and by[2]["reaches"] == [{"pick": 2, "name": "P2", "adp": 15.0}]
        assert by[2]["steals"] == [] and by[2]["league_team_id"] == 12
        # Seat 4 took ADP 30 at 5: a reach, and nothing after ADP
        assert by[4]["reaches"][0]["pick"] == 5 and by[4]["steals"] == [] and by[4]["reach"] == 12.5
        # A pick with no ADP is left out of the average, not counted as on time
        assert by[1]["reach"] == 0.0
        assert by[3]["mine"] is True and by[3]["grade"] == "C" and by[3]["place"] == 3.0

    def test_a_player_who_fell_well_past_his_adp_is_a_steal(self):
        recap = self._recap()
        recap.data.append(_pick(14, 2, 2.0))     # ADP 2 still there at 14: 12 picks after ADP
        seat = {s["slot"]: s for s in draft.recap_of(recap)["seats"]}[2]
        assert seat["steals"] == [{"pick": 14, "name": "P14", "adp": 2.0}]
        assert [p["pick"] for p in seat["reaches"]] == [2]
        assert seat["reach"] == -1.3             # (13 - 5 - 12) / 3: it waited a pick on average

    def test_a_draft_held_in_season_is_measured_on_espns_ranks_of_that_day(self):
        recap = self._recap()
        recap.meta.espn_ranks_as_of = date(2026, 12, 31)
        # Taken at 17 with October's ADP at 33 and ESPN's rank at 10 that morning: a steal's half, no reach
        recap.data = [_pick(17, 3, 33.0, by_me=True, source="dime", rank=10), _pick(18, 4, 20.0, rank=31),
                      _pick(19, 2, 2.0)]
        out = draft.recap_of(recap)
        by = {s["slot"]: s for s in out["seats"]}
        assert (out["measured_by"], out["espn_ranks_as_of"]) == ("espn_rank", "2026-12-31")
        assert by[3]["reach"] == -7.0 and by[3]["reaches"] == [] == by[3]["steals"]
        assert by[4]["reaches"] == [{"pick": 18, "name": "P18", "espn_rank": 31}]
        # Not on ESPN's list that day: left out of the average, whatever October said
        assert by[2]["reach"] is None and by[2]["steals"] == []
        assert out["my_picks"][0]["espn_rank"] == 10 and "adp" not in out["my_picks"][0]
        # Before the season it is the crowd's ADP
        assert draft.recap_of(self._recap())["measured_by"] == "adp"
        assert "espn_ranks_as_of" not in draft.recap_of(self._recap())

    def test_category_leagues_name_each_seat_s_strongest_and_weakest(self):
        seat = draft.recap_of(self._recap())["seats"][0]
        assert seat["strongest"] == ["PTS", "BLK"] and seat["weakest"] == ["REB", "FT_PCT"]
        points = draft.recap_of(self._recap(categories=False))["seats"][0]
        assert points["season_value"] == 899.0 and "strongest" not in points

    def test_the_user_s_picks_say_which_dime_made(self):
        out = draft.recap_of(self._recap())
        assert [(p["pick"], p["by_dime"]) for p in out["my_picks"]] == [(3, True), (6, False)]
        assert out["format"] == "categories" and out["picks_made"] == 8 and out["complete"] is False

    def test_a_pick_dime_sent_to_espn_is_dime_s_though_espn_is_its_source(self):
        out = draft.recap_of(self._recap(), dime_picks=frozenset({6}))
        assert [(p["pick"], p["by_dime"]) for p in out["my_picks"]] == [(3, True), (6, True)]

    def test_a_recap_with_no_seats_says_so(self):
        empty = SimpleNamespace(data=[], seats=[], standings=[], meta=None, message="No picks yet")
        assert draft.recap_of(empty)["note"] == "No picks yet"


# ------------------------------- the tools ------------------------------- #


class TestTools:
    def test_the_recap_is_appended_to_every_tool_list_and_the_draft_tools_to_a_draft_note_s_only(self):
        names = [t["name"] for t in tools.AGENT_TOOLS]
        assert names[names.index("get_draft_recap") + 1:] == ["get_add_limits"]      # appended after it since
        assert [t["name"] for t in agent.DRAFT_TOOLS[-3:]] == ["set_draft_plan", "draft_pick", "recommend_pick"]
        # A draft note's list is the AI desk's (before the asks) with the two appended, so the cached prefix
        # is shared
        assert agent.DRAFT_TOOLS == [*agent._BASE, *draft.DRAFT_ONLY_TOOLS]
        for allowed in (agent.ALLOWED, agent.CHECKIN_ALLOWED):
            assert "get_draft_recap" in allowed
            assert not ({"set_draft_plan", "draft_pick", "recommend_pick"} & allowed)
        assert {"get_draft_recap", "set_draft_plan", "draft_pick", "recommend_pick"} <= agent.DRAFT_ALLOWED

    @pytest.mark.parametrize("tool, model", [
        (draft.GET_DRAFT_RECAP, draft.DraftRecapInput),
        (draft.SET_DRAFT_PLAN, draft.SetDraftPlanInput),
        (draft.DRAFT_PICK, draft.DraftPickInput),
        (draft.RECOMMEND_PICK, draft.RecommendPickInput),
    ])
    def test_the_definitions_match_the_inputs(self, tool, model):
        assert set(tool["input_schema"]["properties"]) == set(model.model_fields)
        assert set(tool["input_schema"]["required"]) == {n for n, f in model.model_fields.items() if f.is_required()}
        assert tool["input_schema"]["additionalProperties"] is False
        assert tool["name"] in agent.STATUS

    def test_dime_s_reason_is_one_line_and_never_empty(self):
        assert draft.RecommendPickInput(room_id=1, player_id=2, reason=" fills\n  the wing ").reason == "fills the wing"
        with pytest.raises(ValueError):
            draft.RecommendPickInput(room_id=1, player_id=2, reason="  ")

    def test_the_plan_is_one_line_and_never_empty(self):
        assert draft.SetDraftPlanInput(room_id=1, plan="  punt   FT%\n bigs early ").plan == "punt FT% bigs early"
        with pytest.raises(ValueError):
            draft.SetDraftPlanInput(room_id=1, plan="   ")

    def test_outside_a_draft_note_the_plan_and_the_pick_are_refused(self):
        ctx = tools.ToolContext(user_id=42, conversation_id=5)
        out = run(tools.run_tool("set_draft_plan", {"room_id": 7, "plan": "x"}, ctx=ctx, allowed=agent.DRAFT_ALLOWED))
        assert out.is_error and "only works in Dime's plan note" in out.content
        out = run(tools.run_tool("draft_pick", {"room_id": 7, "player_id": 1, "reason": "x"}, ctx=ctx,
                                 allowed=agent.DRAFT_ALLOWED))
        assert out.is_error and "only works in Dime's pick note" in out.content
        out = run(tools.run_tool("recommend_pick", {"room_id": 7, "player_id": 1, "reason": "x"}, ctx=ctx,
                                 allowed=agent.DRAFT_ALLOWED))
        assert out.is_error and "recommend_pick only works in Dime's pick note" in out.content
        # And the AI desk's own list doesn't have them at all
        out = run(tools.run_tool("draft_pick", {"room_id": 7, "player_id": 1, "reason": "x"}, ctx=ctx,
                                 allowed=agent.ALLOWED))
        assert out.is_error and out.content == "Unknown tool: draft_pick"

    def test_limits_are_a_short_leash(self):
        limits = agent.Limits.draft()
        assert limits.model_calls == settings.dime_draft_max_model_calls
        assert limits.timeout_seconds == settings.dime_draft_timeout_seconds
        assert limits.model_calls < agent.Limits.chat().model_calls


# ------------------------------- the room's chat ------------------------------- #


def _note(**kw):
    base = dict(kind="pick", seat=False, for_pick=11, state="done", pick=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _drafted(player_id, by_me=False, overall=1, name="Someone"):
    return SimpleNamespace(player_id=player_id, by_me=by_me, overall_pick=overall, player_name=name)


class TestRoomChat:
    def test_the_next_pick_counts_the_pick_on_the_clock(self):
        assert draft._next_pick_words(_detail()) == "10 picks made; the user's next pick is #11 (round 3), on the clock now."
        assert draft._next_pick_words(_detail(picks_until_my_turn=1, pick_count=1)) == \
            "1 pick made; the user's next pick is #11 (round 3), in 1 pick."
        assert draft._next_pick_words(_detail(picks_until_my_turn=4)).endswith("in 4 picks.")
        assert draft._next_pick_words(_detail(my_next_pick=None)) == "10 picks made; the user has no pick left."
        assert draft._next_pick_words(_detail(my_next_pick=None, my_slot=None)).endswith("the user's seat isn't set.")
        assert draft._next_pick_words(_detail(status="completed")).startswith("The draft is finished")

    def test_dime_s_pick_is_said_while_it_stands(self):
        chosen = _note(pick={"player_id": 9, "name": "Mock 009", "reason": "No center yet"})
        line = draft._dime_pick_words([chosen], _detail())
        assert line == 'Your pick for #11, highlighted on the board: Mock 009 (player_id 9): "No center yet".'
        # Being chosen now
        assert "choosing the user's pick for #11 now" in draft._dime_pick_words([_note(state="running")], _detail())
        # Nothing to say: drafted since, failed, for another pick, the seat's, or the draft is over
        assert draft._dime_pick_words([chosen], _detail(picks=[_drafted(9)])) == ""
        assert draft._dime_pick_words([_note(state="failed", pick=chosen.pick)], _detail()) == ""
        assert draft._dime_pick_words([_note(for_pick=14, pick=chosen.pick)], _detail()) == ""
        assert draft._dime_pick_words([_note(seat=True, pick=chosen.pick)], _detail()) == ""
        assert draft._dime_pick_words([chosen], _detail(status="completed")) == ""
        # The newest note for the pick is the one that counts
        assert draft._dime_pick_words([_note(state="failed"), chosen], _detail()) == ""

    def test_the_chat_is_titled_by_the_room(self):
        assert draft.chat_title(_detail()) == "Dime · Atlas mock · chat"
        assert draft.chat_title(_detail(name=None, kind="live")) == "Dime · Live draft · chat"

    def test_a_room_s_chat_takes_the_ai_desk_s_tools_and_the_room_on_every_message(self, monkeypatch):
        from services.dime import agent_service, conversations

        seen: dict = {}
        row = SimpleNamespace(team_id_id=23, kind=conversations.ROOM)

        async def get(conversation_id, user_id):
            return row

        async def claim(*a, pending=None):
            # A room's chat is the user's own turn: it shows while it runs, like the AI desk's
            seen["pending"] = pending
            return True

        async def history(*a):
            return conversations.History()

        async def reserve(user_id):
            return 99

        async def header(user_id, pinned, conversation_id=None):
            return "[Today]"

        async def ensure_on(user_id):
            seen["checked"] = user_id

        async def chat_line(user_id, conversation_id):
            return f"[room of chat {conversation_id}]"

        def start(turn, header_line):
            seen.update(turn=turn, header=header_line)
            return "emitter"

        monkeypatch.setattr(agent_service, "ensure_access", lambda user_id: None)
        monkeypatch.setattr(conversations, "get", get)
        monkeypatch.setattr(conversations, "claim", claim)
        monkeypatch.setattr(conversations, "history", history)
        monkeypatch.setattr(agent_service.spend, "reserve", reserve)
        monkeypatch.setattr(agent, "header", header)
        monkeypatch.setattr(draft, "ensure_on", ensure_on)
        monkeypatch.setattr(draft, "chat_line", chat_line)
        monkeypatch.setattr(agent, "start", start)
        assert run(agent_service.AgentService.start_turn(5, 42, "Plan my draft")) == "emitter"
        assert seen["checked"] == 42
        assert seen["header"] == "[Today]\n[room of chat 5]"
        assert seen["turn"].tools is agent.TOOLS and seen["turn"].allowed is agent.ALLOWED
        assert seen["turn"].draft_note_id is None
        assert seen["pending"]["message"] == "Plan my draft" and seen["turn"].pending_since is not None


# ------------------------------- the switch ------------------------------- #


class TestSwitch:
    def test_with_the_ai_off_the_room_shows_no_dime_and_starts_are_refused(self, monkeypatch):
        # The draft has no switch of its own: it comes and goes with the AI desk
        monkeypatch.setattr(settings, "ai_enabled", False)
        monkeypatch.setattr(settings, "ai_agent_user_ids", [42])
        assert draft.enabled() is False
        view = run(draft.room_view(42, _room()))
        assert view["enabled"] is False and view["available"] is False and view["notes"] == []
        with pytest.raises(ServiceUnavailableError) as err:
            run(draft.start(42, _room(), draft.PLAN))
        assert err.value.error_code == "AI_DISABLED"
        with pytest.raises(ServiceUnavailableError):
            run(draft.set_seat(42, _room(), True))
        monkeypatch.setattr(settings, "ai_enabled", True)
        assert draft.enabled() is True

    def test_the_account_s_switch_off_hides_dime_and_refuses_starts(self, monkeypatch):
        monkeypatch.setattr(settings, "ai_enabled", True)
        monkeypatch.setattr(settings, "ai_agent_user_ids", [42])

        async def switches(user_id):
            assert user_id == 42
            return SimpleNamespace(draft_rooms=False, memory=True)

        monkeypatch.setattr(draft, "features", switches)
        view = run(draft.room_view(42, _room()))
        assert view["switched_off"] is True and view["available"] is False and view["notes"] == []
        for call in (lambda: draft.start(42, _room(), draft.PLAN), lambda: draft.set_notes(42, _room(), True),
                     lambda: draft.set_seat(42, _room(), True)):
            with pytest.raises(ConflictError) as err:
                run(call())
            assert err.value.error_code == "AI_DRAFT_SWITCHED_OFF" and err.value.status_code == 409

    def test_the_seat_hands_back_once_the_switch_goes_off(self, monkeypatch):
        seen: dict = {}

        async def touch(session_id):
            return draft.SEAT_DRAFTING

        async def seat_off(session_id, reason):
            seen["reason"] = reason

        async def switches(user_id):
            return SimpleNamespace(draft_rooms=False, memory=True)

        monkeypatch.setattr(draft, "_touch_seat", touch)
        monkeypatch.setattr(draft, "_seat_off", seat_off)
        monkeypatch.setattr(draft, "features", switches)
        assert run(draft.seat_loop(42, 7)) == "switched_off"
        assert seen == {"reason": "switched_off"}

    def _seat(self, monkeypatch, *, busy_starts=0, busy_looks=(), note_state=draft.DONE, took=1):
        """A seat on the clock in a room where `start` finds another note running `busy_starts`
        times, and `_busy` answers from `busy_looks` (then False). What happened is on the result."""
        from services.drafts import draft_mock_service
        seen = SimpleNamespace(starts=0, slept=[], looks=list(busy_looks), touched=0, off=None, advanced=[])
        detail = _detail(my_next_pick=11, picks_until_my_turn=0)

        async def touch(session_id):
            seen.touched += 1
            return draft.SEAT_DRAFTING

        async def seat_off(session_id, reason):
            seen.off = reason

        async def switches(user_id):
            return SimpleNamespace(draft_rooms=True, memory=True)

        async def owned(name, fn, *args):
            return _room()

        async def read_detail(session_id):
            return detail

        async def start(user_id, room, kind, *, seat=False):
            assert (kind, seat) == (draft.PICK, True)
            seen.starts += 1
            if seen.starts <= busy_starts:
                raise ConflictError("AI_DRAFT_BUSY", "Dime is already writing a note in this room; wait for it")
            return draft.Started(9, None)

        async def note(note_id):
            detail.my_next_pick = None          # the pick is in: none of the user's picks are left
            return SimpleNamespace(state=note_state, took=took)

        async def busy(session_id):
            return seen.looks.pop(0) if seen.looks else False

        async def sleep(seconds):
            seen.slept.append(seconds)

        async def advance(session_id, req):
            seen.advanced.append(req.until)

        monkeypatch.setattr(draft, "_touch_seat", touch)
        monkeypatch.setattr(draft, "_seat_off", seat_off)
        monkeypatch.setattr(draft, "features", switches)
        monkeypatch.setattr(draft, "run_db", owned)
        monkeypatch.setattr(draft, "_detail", read_detail)
        monkeypatch.setattr(draft, "start", start)
        monkeypatch.setattr(draft, "_note", note)
        monkeypatch.setattr(draft, "_busy", busy)
        monkeypatch.setattr(draft.asyncio, "sleep", sleep)
        monkeypatch.setattr(draft_mock_service.DraftMockService, "advance", advance)
        return seen

    def test_the_seat_waits_for_a_note_being_written_and_then_makes_its_pick(self, monkeypatch):
        # The user asked for a plan while Dime holds the seat, and the seat's turn comes before it is written
        seen = self._seat(monkeypatch, busy_starts=1, busy_looks=[True, True, False])
        assert run(draft.seat_loop(42, 7)) == "done"
        assert seen.starts == 2 and seen.slept == [draft._BUSY_WAIT] * 3      # looked three times, then picked
        assert seen.touched >= 5                                               # the seat stayed live while it waited
        assert seen.advanced == ["end"] and seen.off == "done"

    def test_a_pick_that_went_in_keeps_the_seat_even_when_its_note_failed(self, monkeypatch):
        seen = self._seat(monkeypatch, note_state=draft.FAILED)
        assert run(draft.seat_loop(42, 7)) == "done" and seen.off == "done"

    def test_a_note_without_a_pick_hands_the_seat_back(self, monkeypatch):
        seen = self._seat(monkeypatch, note_state=draft.FAILED, took=None)
        assert run(draft.seat_loop(42, 7)) == "pick_failed" and seen.off == "pick_failed"

    def test_the_seat_hands_back_when_notes_keep_the_room_busy(self, monkeypatch):
        seen = self._seat(monkeypatch, busy_starts=99, busy_looks=[])
        assert run(draft.seat_loop(42, 7)) == "ai_draft_busy"
        assert seen.starts == draft._BUSY_WAITS + 1 and seen.off == "ai_draft_busy"

    def test_a_wait_ends_at_what_a_note_may_take(self, monkeypatch):
        monkeypatch.setattr(settings, "dime_draft_timeout_seconds", 4.0)
        seen = self._seat(monkeypatch, busy_starts=1, busy_looks=[True] * 500)
        assert run(draft.seat_loop(42, 7)) == "done"                           # `start` sweeps a note that old
        assert sum(seen.slept) == 4.0 + draft._STALE_MARGIN.total_seconds()

    def test_on_a_user_off_the_ai_desk_s_list_sees_no_dime(self, monkeypatch):
        monkeypatch.setattr(settings, "ai_enabled", True)
        monkeypatch.setattr(settings, "ai_agent_user_ids", [1])
        view = run(draft.room_view(42, _room()))
        assert view["enabled"] is True and view["available"] is False
