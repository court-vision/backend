"""
services/event_jobs.py: cron-runner's event jobs for Dime's events and the late-scratch swap (the
trigger runner's step 2). The database calls and the swap itself are stubbed.
"""

import asyncio
from datetime import date

import pytest

from schemas.common import ApiStatus
from schemas.events import EventIn, EventsReq
from schemas.lineup_editor import LineupMoveResult, LineupReactData, LineupReactResp, LineupReactTeam
from services import event_jobs
from services import late_scratch_service as late
from services.notification_service import NotificationResult

WEMBY = 1641705


def change(pid=WEMBY, day="2026-12-10", verdict="out", at="2026-12-10T22:40:00+00:00", **extra):
    return {"player_id": pid, "game_date": day, "verdict": verdict, "previous_verdict": "available",
            "reason": "Left Ankle; Sprain", "source": "nba_report", "changed_at": at, **extra}


def reaction(event_id, *changes):
    pids = sorted({c["player_id"] for c in changes})
    days = sorted({c["game_date"] for c in changes})
    return EventIn(id=event_id, kind="verdict.reaction", keys={"players": pids, "dates": days, "changes": list(changes)})


def news(event_id, *items):
    return EventIn(id=event_id, kind="news.stored", keys={"items": list(items)})


def test_the_keys_each_job_reads():
    events = [news(3, 11, 12), reaction(2, change(at="2026-12-10T22:41:00+00:00"), change(pid=7, at=None)),
              news(4, 12, 13), EventIn(id=5, kind="verdict.changed", keys={"players": [9]})]

    assert event_jobs.news_ids(events) == [11, 12, 13]
    assert event_jobs.verdict_keys(events) == [(WEMBY, date(2026, 12, 10)), (7, date(2026, 12, 10))]
    # in the order the verdicts changed, a change with no time last
    assert [c["player_id"] for c in event_jobs.changes(events[1])] == [WEMBY, 7]


def test_dime_hears_the_verdicts_and_the_news(monkeypatch):
    from services.ai import events as ai_events

    seen = []

    async def receive(verdicts, items):
        seen.append((verdicts, items))
        return {"off": False, "teams": 2, "facts": 3, "recorded": 1, "started": []}

    monkeypatch.setattr(ai_events, "receive", receive)
    resp = asyncio.run(event_jobs.dime(EventsReq(events=[reaction(1, change()), news(2, 40)])))

    assert seen == [([(WEMBY, date(2026, 12, 10))], [40])]
    assert resp.status == ApiStatus.SUCCESS and resp.data.recorded == 1 and resp.data.verdicts == 1


@pytest.fixture
def swap(monkeypatch):
    """The swap, the claims and the emails, stubbed: what was answered, claimed and mailed."""
    state = {"claimed": set(), "released": [], "reacted": [], "mailed": [], "teams": None, "raise": set()}

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def claim(event_id, item):
        if (event_id, item) in state["claimed"]:
            return False
        state["claimed"].add((event_id, item))
        return True

    def release(event_id, item):
        state["claimed"].discard((event_id, item))
        state["released"].append((event_id, item))

    async def react(req):
        if req.player_id in state["raise"]:
            raise RuntimeError("board read blew up")
        state["reacted"].append(req)
        teams = state["teams"] or []
        return LineupReactResp(status=ApiStatus.SUCCESS, message="ok",
                               data=LineupReactData(player_id=req.player_id, verdict=req.verdict, teams=teams))

    def send(req, team):
        state["mailed"].append((req.player_id, team.team_id))
        return True

    monkeypatch.setattr(event_jobs, "run_db", run_db)
    monkeypatch.setattr(event_jobs, "claim", claim)
    monkeypatch.setattr(event_jobs, "release", release)
    monkeypatch.setattr(late.LateScratchService, "react", staticmethod(react))
    monkeypatch.setattr(event_jobs, "_send", send)
    return state


MOVE = LineupMoveResult(player_id=WEMBY, name="Victor Wembanyama", from_slot_id=0, from_slot="C", to_slot_id=12,
                        to_slot="BE", role="bench")


def test_each_change_is_answered_once_in_order_and_the_owners_who_hear_are_emailed(swap):
    swap["teams"] = [
        LineupReactTeam(team_id=21, user_id=11, level="act", outcome="applied", moves=[MOVE]),
        LineupReactTeam(team_id=22, user_id=12, level="notify", outcome="planned", moves=[MOVE]),
        LineupReactTeam(team_id=23, user_id=13, level="act", outcome="noop"),
    ]
    late_one = change(pid=7, at="2026-12-10T22:45:00+00:00")
    early_one = change(at="2026-12-10T22:40:00+00:00")
    req = EventsReq(events=[reaction(1, late_one, early_one)])

    resp = asyncio.run(event_jobs.late_scratch(req))

    assert resp.status == ApiStatus.SUCCESS
    assert [r.player_id for r in swap["reacted"]] == [WEMBY, 7]
    first = swap["reacted"][0]
    assert (first.verdict, first.previous_verdict, first.reason, first.source) == (
        "out", "available", "Left Ankle; Sprain", "nba_report")
    assert first.changed_at.isoformat() == "2026-12-10T22:40:00+00:00"
    assert swap["mailed"] == [(WEMBY, 21), (WEMBY, 22), (7, 21), (7, 22)]
    assert [(a.player_id, a.teams, a.applied, a.emailed) for a in resp.data.answered] == [
        (WEMBY, 3, 1, 2), (7, 3, 1, 2)]

    # cron-runner sends it again (a retry after a timeout): nothing is answered or mailed twice
    again = asyncio.run(event_jobs.late_scratch(req))
    assert again.data.answered == [] and again.data.already_answered == 2
    assert len(swap["reacted"]) == 2 and len(swap["mailed"]) == 4


def test_a_change_whose_answer_raised_is_released_and_the_call_asks_to_be_sent_again(swap):
    swap["raise"] = {7}
    req = EventsReq(events=[reaction(1, change(), change(pid=7))])

    resp = asyncio.run(event_jobs.late_scratch(req))

    assert resp.status == ApiStatus.SERVER_ERROR
    assert swap["released"] == [(1, "7:2026-12-10")]
    assert [a.player_id for a in resp.data.answered] == [WEMBY]

    swap["raise"] = set()
    retry = asyncio.run(event_jobs.late_scratch(req))
    assert retry.status == ApiStatus.SUCCESS
    assert [a.player_id for a in retry.data.answered] == [7] and retry.data.already_answered == 1


def test_a_change_the_swap_does_not_answer_is_counted_not_sent(swap):
    req = EventsReq(events=[reaction(1, change(verdict="questionable")), news(2, 5)])

    resp = asyncio.run(event_jobs.late_scratch(req))

    assert resp.status == ApiStatus.SUCCESS
    assert resp.data.unreadable == 1 and resp.data.changes == 1 and swap["reacted"] == []


def test_the_email_says_what_the_swap_did(monkeypatch):
    sent = []

    class Notifier:
        def send_late_scratch_result(self, user, team, result, prefs=None):
            sent.append((user, team, result, prefs))
            return NotificationResult(success=True)

    monkeypatch.setattr(event_jobs, "recipient", lambda user_id, team_id: ("user", "team", "prefs"))
    monkeypatch.setattr(event_jobs, "NotificationService", Notifier)
    req = event_jobs._request(change())
    team = LineupReactTeam(team_id=21, user_id=11, level="notify", outcome="planned", moves=[MOVE],
                           player_name="Victor Wembanyama", reason="tier_a_bench")

    assert event_jobs._send(req, team) is True
    [(_, _, body, prefs)] = sent
    assert prefs == "prefs"
    assert body["outcome"] == "planned" and body["level"] == "notify" and body["verdict"] == "out"
    assert body["injury"] == "Left Ankle; Sprain" and body["source"] == "nba_report"
    assert body["changed_at"] == "2026-12-10T22:40:00+00:00" and body["moves"][0]["to_slot"] == "BE"


def test_an_owner_who_is_gone_is_not_emailed(monkeypatch):
    monkeypatch.setattr(event_jobs, "recipient", lambda user_id, team_id: None)
    team = LineupReactTeam(team_id=21, user_id=11, level="act", outcome="applied", moves=[MOVE])
    assert event_jobs._send(event_jobs._request(change()), team) is False
