"""
services/late_scratch_flow.py: one pass over a verdict change, as a step of the late scratch's flow. The swap,
the ledger's queries and the emails are stubbed here (the queries themselves: the integration tests).
"""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from schemas.common import ApiStatus
from schemas.flows import ScratchedPlayer
from schemas.lineup_editor import LineupMoveResult, LineupReactData, LineupReactResp, LineupReactTeam
from services import late_scratch_flow as flow
from services import late_scratch_service as late
from cv_core.notifications import NotificationResult

WEMBY = 1641705
NIGHT = date(2026, 12, 10)
CHANGED = datetime(2026, 12, 10, 22, 40, tzinfo=timezone.utc)
NOW = CHANGED + timedelta(minutes=1)
TIP = datetime(2026, 12, 11, 0, 30, tzinfo=timezone.utc)
MOVE = LineupMoveResult(player_id=WEMBY, name="Victor Wembanyama", from_slot_id=0, from_slot="C", to_slot_id=12,
                        to_slot="BE", role="bench")


def scratched(**over) -> ScratchedPlayer:
    return ScratchedPlayer(**{"player_id": WEMBY, "game_date": NIGHT, "verdict": "out", "previous_verdict": "available",
                              "reason": "Left Ankle; Sprain", "source": "nba_report", "changed_at": CHANGED, **over})


def team(team_id, outcome="applied", reason=None, level="act") -> LineupReactTeam:
    moves = [MOVE] if outcome in flow.EMAILED_OUTCOMES else []
    return LineupReactTeam(team_id=team_id, user_id=team_id - 10, level=level, outcome=outcome, reason=reason,
                           moves=moves)


@pytest.fixture
def passes(monkeypatch):
    state = {"claim": flow.Claim("claimed", NOW, 1), "stands": flow.Standing("out", CHANGED, TIP), "teams": [],
             "calls": [], "now": NOW}

    async def run_db(name, fn, *args, **kwargs):
        got = fn(*args, **kwargs)
        return got

    async def react(req, skip=frozenset()):
        state["calls"].append(("react", req.verdict))
        state["swap"] = req
        if isinstance(state["teams"], Exception):
            raise state["teams"]
        state["now"] = state.get("then", state["now"])
        return LineupReactResp(status=ApiStatus.SUCCESS, message="ok", data=LineupReactData(
            player_id=req.player_id, verdict=req.verdict, teams=[t for t in state["teams"] if t.team_id not in skip]))

    async def send(_req, t):
        state["calls"].append(("mail", t.team_id))
        return True

    monkeypatch.setattr(flow, "run_db", run_db)
    monkeypatch.setattr(flow, "_now", lambda: state["now"])
    monkeypatch.setattr(flow, "claim", lambda req: state["claim"])
    monkeypatch.setattr(flow, "standing", lambda *_: state["stands"])
    monkeypatch.setattr(flow, "close", lambda req: state["calls"].append("close"))
    monkeypatch.setattr(flow, "release", lambda req, held: state["calls"].append(("release", held.at)))
    monkeypatch.setattr(flow, "answered_teams", lambda req: state.get("done", frozenset()))
    monkeypatch.setattr(flow, "team_answered", lambda req, tid: state["calls"].append(("answered", tid)))
    monkeypatch.setattr(flow, "_send", send)
    monkeypatch.setattr(late.LateScratchService, "react", staticmethod(react))
    return state


def answer(**over):
    return asyncio.run(flow.answer(scratched(**over)))


def test_every_team_is_recorded_before_its_email_and_the_change_is_closed(passes):
    passes["teams"] = [team(21), team(22, "planned", level="notify"), team(23, "noop")]
    got = answer()
    assert (got.outcome, got.teams, got.applied, got.emailed, got.due_at) == ("answered", 3, 1, 2, None)
    assert passes["calls"] == [("react", "out"), ("answered", 21), ("mail", 21), ("answered", 22), ("mail", 22),
                               ("answered", 23), "close"]
    swap = passes["swap"]
    assert (swap.player_id, swap.game_date, swap.previous_verdict, swap.reason, swap.source, swap.changed_at) == (
        WEMBY, NIGHT, "available", "Left Ankle; Sprain", "nba_report", CHANGED)


def test_a_change_answered_before_is_known_and_one_being_answered_is_asked_again(passes):
    passes["claim"] = flow.Claim("done")
    assert answer().outcome == "known"
    passes["claim"] = flow.Claim("busy")
    got = answer()
    assert (got.outcome, got.due_at) == ("again", NOW + timedelta(minutes=1)) and passes["calls"] == []


@pytest.mark.parametrize("stands", [flow.Standing("available", CHANGED + timedelta(minutes=5), TIP),
                                    flow.Standing("out", CHANGED + timedelta(minutes=5), TIP)],
                         ids=["another verdict", "the same verdict, changed again since"])
def test_a_change_the_verdict_has_moved_past_is_closed_unanswered(passes, stands):
    passes["stands"] = stands
    assert answer().outcome == "superseded" and passes["calls"] == ["close"]


def test_a_verdict_no_swap_answers_calls_for_nothing(passes):
    assert answer(verdict="questionable").outcome == "superseded" and passes["calls"] == []


def test_once_his_game_has_tipped_nothing_is_left_to_do(passes):
    passes["now"] = TIP
    assert answer().outcome == "known" and passes["calls"] == ["close"]
    # Under way before its scheduled time, and with no tip known, by the date
    passes.update(now=NOW, stands=flow.Standing("out", CHANGED, TIP, started=True))
    assert answer().outcome == "known"
    passes.update(now=NOW, stands=flow.Standing("out", CHANGED))
    assert answer().outcome == "answered"
    passes.update(now=NOW + timedelta(days=1))
    assert answer().outcome == "known"


def test_a_team_that_could_not_be_answered_yet_is_asked_about_again(passes):
    passes["teams"] = [team(21), team(23, "failed", "read_failed"), team(24, "skipped", "busy")]
    got = answer()
    assert (got.outcome, got.teams, got.applied, got.emailed) == ("again", 1, 1, 1)
    assert got.due_at == NOW + timedelta(minutes=1)
    assert passes["calls"][-1] == ("release", NOW) and "close" not in passes["calls"]

    # Its game tipped while the pass ran: whatever is left is final
    passes.update(calls=[], then=TIP)
    got = answer()
    assert (got.outcome, got.teams) == ("answered", 3) and passes["calls"][-1] == "close"


def test_a_pass_that_raised_lets_go_of_the_change(passes):
    passes["teams"] = RuntimeError("the engine blew up")
    got = answer()
    assert (got.outcome, got.due_at) == ("again", NOW + timedelta(minutes=1))
    assert passes["calls"] == [("react", "out"), ("release", NOW)]


def test_it_is_asked_further_out_each_time_with_a_last_try_before_the_tip():
    minutes = [int((flow.again_at(NOW, n, None) - NOW).total_seconds() / 60) for n in range(1, 7)]
    assert minutes == [1, 2, 4, 8, 10, 10]
    late_now = TIP - timedelta(minutes=8)
    assert flow.again_at(late_now, 5, TIP) == TIP - timedelta(minutes=2)
    assert flow.again_at(TIP - timedelta(seconds=30), 9, TIP) == TIP + timedelta(seconds=30)    # which finds it over


def test_the_email_says_what_the_swap_did(monkeypatch):
    sent = []

    class Notifier:
        def send_late_scratch_result(self, user, team, result, prefs=None):
            sent.append((user, team, result, prefs))
            return NotificationResult(success=True)

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(flow, "run_db", run_db)
    monkeypatch.setattr(flow, "recipient", lambda user_id, team_id: ("user", "team", "prefs"))
    monkeypatch.setattr(flow, "NotificationService", Notifier)
    about = LineupReactTeam(team_id=21, user_id=11, level="notify", outcome="planned", moves=[MOVE],
                            player_name="Victor Wembanyama", reason="tier_a_bench")

    assert asyncio.run(flow._send(scratched(), about)) is True
    [(_, _, body, prefs)] = sent
    assert prefs == "prefs"
    assert body["outcome"] == "planned" and body["level"] == "notify" and body["verdict"] == "out"
    assert body["injury"] == "Left Ankle; Sprain" and body["source"] == "nba_report"
    assert body["changed_at"] == "2026-12-10T22:40:00+00:00" and body["moves"][0]["to_slot"] == "BE"


def test_an_owner_who_is_gone_is_not_emailed(monkeypatch):
    seen = []

    async def run_db(name, fn, *args, **kwargs):
        seen.append(name)   # the recipient's queries go through the pooled-connection runner
        return fn(*args, **kwargs)

    monkeypatch.setattr(flow, "run_db", run_db)
    monkeypatch.setattr(flow, "recipient", lambda user_id, team_id: None)
    assert asyncio.run(flow._send(scratched(), team(21))) is False
    assert seen == ["late_scratch.recipient"]
