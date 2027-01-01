"""
services/dime/ask_moves.py: the one move an ask may carry and the user may let Dime send, without Postgres or ESPN.
The board and the checks are test_ai_proposals' own.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import AppError
from services.dime import ask_moves, proposals
from tests.unit.test_ai_proposals import (  # noqa: F401  (`checks` and `proposing` are fixtures)
    BE, EDWARDS, JOKIC, KAWHI, LEAGUE, NBA_EDWARDS, NBA_JOKIC, NBA_KAWHI, TEAM, TODAY, UT, WEEK, checks, proposing, row,
)

pytestmark = pytest.mark.unit

TONIGHT = datetime(2026, 10, 21, 19, 30, tzinfo=timezone.utc)       # 3:30 PM EDT, matchup day 2
TOMORROW = date(2026, 10, 22)
SWAP = {"add": NBA_KAWHI, "drop": NBA_EDWARDS}
BENCH = [{"player_id": NBA_JOKIC, "to_slot": "BE"}, {"player_id": NBA_EDWARDS, "to_slot": "UT"}]


@pytest.fixture
def week(proposing, monkeypatch):  # noqa: F811
    """The matchup of Oct 19 to 25, its day 2 still open at the ask's time."""
    async def direct(name, fn, *args):
        return fn(*args)

    def matchup(day):
        if not WEEK["start_date"] <= day <= WEEK["end_date"]:
            return None
        return {**WEEK, "current_day_index": (day - WEEK["start_date"]).days}

    monkeypatch.setattr(ask_moves, "run_db", direct)
    monkeypatch.setattr(ask_moves, "_first_open_day", lambda made_on, today, at: proposing.first_open)
    monkeypatch.setattr(ask_moves.schedule_service, "get_current_matchup", matchup)
    monkeypatch.setattr(ask_moves.schedule_service, "get_nba_today", lambda: TODAY)
    return proposing


def check(at=TONIGHT, **move):
    return asyncio.run(ask_moves.check(TEAM, LEAGUE, ask_moves.AskMoveInput.model_validate(move), at))


class TestInput:
    @pytest.mark.parametrize("move, why", [
        ({}, "name an add"), ({"date": "2026-10-21"}, "name an add"), ({**SWAP, "slots": BENCH}, "not both kinds"),
        ({"add": 1, "drop": 1}, "same player"), ({"slots": [BENCH[0], BENCH[0]]}, "at most one move"),
        ({"slots": []}, "at least 1"), ({"add": 0}, "greater than 0"), ({"add": 1, "player": 2}, "Extra inputs")])
    def test_it_is_one_move_and_a_whole_one(self, move, why):
        with pytest.raises(ValueError, match=why):
            ask_moves.AskMoveInput.model_validate(move)


class TestCheck:
    def test_an_add_and_a_drop_are_kept_with_who_they_are_and_their_day(self, week):
        assert check(**SWAP) == {
            "kind": "transaction", "date": "2026-10-21", "moves": [],
            "add": {"espn_id": KAWHI, "nba_player_id": NBA_KAWHI, "name": "Kawhi Leonard", "team": "LAC"},
            "drop": {"espn_id": EDWARDS, "nba_player_id": NBA_EDWARDS, "name": "Anthony Edwards", "team": "MIN"}}
        assert week.inserted == []                     # no proposal is made before the time comes

    def test_after_the_day_s_first_tip_it_counts_for_the_next_day(self, week):
        week.first_open = 3
        assert check(**SWAP)["date"] == "2026-10-22"
        with pytest.raises(AppError, match="too late for Wed Oct 21"):
            check(**SWAP, date="2026-10-21")
        assert check(**SWAP, date="2026-10-24")["date"] == "2026-10-24"

    def test_a_drop_alone_is_for_the_day_it_is_made_on(self, week):
        """propose_move makes none for a later day, so the user isn't asked to approve one."""
        assert check(drop=NBA_EDWARDS)["date"] == "2026-10-21"
        with pytest.raises(AppError, match="A drop on its own can only be made on its day") as e:
            check(drop=NBA_EDWARDS, date="2026-10-22")
        assert e.value.error_code == "AI_ASK_INVALID"
        week.first_open = 3                            # timed after the day's first tip
        with pytest.raises(AppError, match="A drop on its own can only be made on its day"):
            check(drop=NBA_EDWARDS)

    def test_its_day_is_in_the_matchup_it_is_made_in(self, week):
        with pytest.raises(AppError, match="a day of the matchup it is made in"):
            check(**SWAP, date="2026-10-26")
        with pytest.raises(AppError, match="No matchup is on the calendar"):
            check(at=TONIGHT + timedelta(days=30), **SWAP)

    def test_one_that_couldn_t_be_made_now_is_refused_with_why(self, week):
        week.lane_holders = {EDWARDS}
        with pytest.raises(AppError, match="Anthony Edwards holds the spot a stream lane is streaming") as e:
            check(**SWAP)
        assert e.value.error_code == "AI_ASK_INVALID"
        week.lane_holders = set()
        with pytest.raises(AppError, match="The roster is full"):
            check(add=NBA_KAWHI)

    def test_a_player_who_plays_by_then_isn_t_a_problem_yet(self, week):
        """What only holds right now, such as a game under way, is asked again when the move is made."""
        check(**SWAP)
        assert week.validate_args == (KAWHI, EDWARDS, True)

    def test_slots_are_kept_as_the_lineup_s_moves(self, week, monkeypatch):
        async def day_board(team, league_info, day):
            return SimpleNamespace(state=week.board, dropped={})

        monkeypatch.setattr(proposals, "_day_board", day_board)
        monkeypatch.setattr(proposals, "_lineup_problems", lambda state, moves, dropped: week.trouble)
        week.trouble = []
        move = check(slots=BENCH)
        assert (move["kind"], move["date"], move["add"], move["drop"]) == ("lineup", "2026-10-21", None, None)
        assert {(m["espn_id"], m["to_slot_id"]) for m in move["moves"]} == {(JOKIC, BE), (EDWARDS, UT)}
        # The lineup of a day is edited until the day turns, whatever has tipped
        week.first_open = 3
        assert check(slots=BENCH)["date"] == "2026-10-21"
        week.trouble = ["Anthony Edwards can't play UT."]
        with pytest.raises(AppError, match="can't play UT"):
            check(slots=BENCH)


def move(**kw):
    base = {"kind": "transaction", "date": "2026-10-21", "moves": [],
            "add": {"espn_id": KAWHI, "nba_player_id": NBA_KAWHI, "name": "Kawhi Leonard", "team": "LAC"},
            "drop": {"espn_id": EDWARDS, "nba_player_id": NBA_EDWARDS, "name": "Anthony Edwards", "team": "MIN"}}
    return {**base, **kw}


def slot(espn_id, to, name="Nikola Jokic", nba_id=NBA_JOKIC):
    return {"role": "bench" if to == BE else "start", "espn_id": espn_id, "nba_player_id": nba_id, "name": name, "from_slot": "UT", "from_slot_id": UT,
            "to_slot": "BE" if to == BE else "UT", "to_slot_id": to}


LINEUP = move(kind="lineup", add=None, drop=None, moves=[slot(JOKIC, BE), slot(EDWARDS, UT, "Anthony Edwards", NBA_EDWARDS)])


class TestIsIt:
    def test_the_same_players_for_the_same_day(self):
        assert ask_moves.is_it(move(), row())
        assert ask_moves.is_it(move(date="2026-10-22"), row(kind="scheduled", nba_date=TOMORROW))
        assert ask_moves.is_it(move(drop=None), row(drop_player_id=None))

    @pytest.mark.parametrize("other", [dict(add_player_id=JOKIC), dict(add_player_id=None), dict(drop_player_id=JOKIC),
                                       dict(drop_player_id=None), dict(nba_date=TOMORROW), dict(kind="steer"),
                                       dict(kind="lane"), dict(kind="lineup", moves=[])])
    def test_anything_else_is_another_move(self, other):
        assert not ask_moves.is_it(move(), row(**other))

    def test_an_ask_with_no_move_matches_nothing(self):
        assert not ask_moves.is_it(None, row())

    def test_a_lineup_is_the_same_players_to_the_same_slots(self):
        same = dict(kind="lineup", add_player_id=None, drop_player_id=None)
        assert ask_moves.is_it(LINEUP, row(**same, moves=list(reversed(LINEUP["moves"]))))
        assert not ask_moves.is_it(LINEUP, row(**same, moves=LINEUP["moves"][:1]))
        assert not ask_moves.is_it(LINEUP, row(**same, moves=[slot(JOKIC, UT), LINEUP["moves"][1]]))
        assert not ask_moves.is_it(LINEUP, row(**same, moves=LINEUP["moves"], nba_date=TOMORROW))
        assert not ask_moves.is_it(LINEUP, row(moves=LINEUP["moves"]))


class TestWords:
    def test_the_move_as_the_ask_shows_it(self):
        assert ask_moves.summary(move()) == "Add Kawhi Leonard, drop Anthony Edwards, for Wed 10/21"
        assert ask_moves.summary(move(add=None)) == "Drop Anthony Edwards, for Wed 10/21"
        assert ask_moves.summary(LINEUP) == "Start Anthony Edwards, bench Nikola Jokic, for Wed 10/21"

    def test_the_call_that_makes_it_names_nba_ids_only(self, week):
        said = ask_moves.call(move(), TODAY)
        assert said == (f"propose_move for day 2 (2026-10-21) with add {NBA_KAWHI} (Kawhi Leonard) and drop {NBA_EDWARDS} "
                        "(Anthony Edwards)")
        assert ask_moves.call(LINEUP, TODAY) == (
            f"propose_lineup for day 2 (2026-10-21) with these moves: Nikola Jokic (player_id {NBA_JOKIC}) to BE, "
            f"Anthony Edwards (player_id {NBA_EDWARDS}) to UT")

    def test_an_automation_at_ai_sends_it_by_itself(self):
        def team(**kw):
            return SimpleNamespace(**{"ai_rows": [], "autopilot": False, "paused_at": None, **kw})
        assert ask_moves.automatic(move(), team(ai_rows=["daily_actions"])) and ask_moves.automatic(LINEUP, team(autopilot=True))
        assert not ask_moves.automatic(move(), team(ai_rows=["lineup"])) and not ask_moves.automatic(move(), None)
        assert not ask_moves.automatic(LINEUP, team(ai_rows=["lineup"], paused_at=TONIGHT))
