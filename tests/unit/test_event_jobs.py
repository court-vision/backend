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


def test_dime_reads_the_kinds_of_migration_0075_and_the_kinds_they_replace():
    """dime.news and dime.verdicts are what the bus records for Dime since 0075 (only for players on a
    listening team's stored roster); news.stored and verdict.reaction are still read, so a call made
    across the switch loses nothing. The keys are the same shape."""
    new = [EventIn(id=7, kind="dime.news", keys={"items": [13, 14]}),
           EventIn(id=8, kind="dime.verdicts", keys={"players": [WEMBY], "changes": [change(day="2026-12-11")]})]
    old = [news(3, 12, 13), reaction(2, change())]

    assert event_jobs.news_ids(old + new) == [12, 13, 14]
    assert event_jobs.verdict_keys(old + new) == [(WEMBY, date(2026, 12, 10)), (WEMBY, date(2026, 12, 11))]
    # The late-scratch job still takes the availability run's own event, never Dime's copy of it
    assert [e.id for e in event_jobs._of(new, event_jobs.VERDICT_REACTION)] == []


@pytest.fixture
def swap(monkeypatch):
    """The swap, the claims and the emails, stubbed: what was answered, claimed and mailed."""
    state = {"claims": {}, "released": [], "reacted": [], "skipped": [], "mailed": [], "teams": None,
             "raise": set(), "stored": {}, "team_rows": set(), "today": date(2026, 12, 10)}

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def claim(event_id, item):
        held = state["claims"].get((event_id, item))
        if held is None:
            state["claims"][(event_id, item)] = "claimed"
            return "claimed"
        return "done" if held == "answered" else "busy"

    def answered(event_id, item):
        state["claims"][(event_id, item)] = "answered"

    def release(event_id, item):
        state["claims"].pop((event_id, item), None)
        state["released"].append((event_id, item))

    def stored_verdict(player_id, game_date):
        return state["stored"].get(player_id, "out")

    def answered_teams(event_id, item):
        return frozenset(t for (e, i, t) in state["team_rows"] if (e, i) == (event_id, item))

    def team_answered(event_id, item, team_id):
        state["team_rows"].add((event_id, item, team_id))

    async def react(req, skip=frozenset()):
        if req.player_id in state["raise"]:
            raise RuntimeError("board read blew up")
        state["reacted"].append(req)
        state["skipped"].append(skip)
        teams = [t for t in state["teams"] or [] if t.team_id not in skip]
        return LineupReactResp(status=ApiStatus.SUCCESS, message="ok",
                               data=LineupReactData(player_id=req.player_id, verdict=req.verdict, teams=teams))

    async def send(req, team):
        state["mailed"].append((req.player_id, team.team_id))
        return True

    monkeypatch.setattr(event_jobs, "run_db", run_db)
    monkeypatch.setattr(event_jobs, "claim", claim)
    monkeypatch.setattr(event_jobs, "answered", answered)
    monkeypatch.setattr(event_jobs, "release", release)
    monkeypatch.setattr(event_jobs, "stored_verdict", stored_verdict)
    monkeypatch.setattr(event_jobs, "answered_teams", answered_teams)
    monkeypatch.setattr(event_jobs, "team_answered", team_answered)
    monkeypatch.setattr(event_jobs, "nba_date_et", lambda: state["today"])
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


def test_a_change_the_verdict_has_moved_past_is_not_answered(swap):
    """Out, then back to available before a retry reached the first: the stored verdict is the
    newer one, so the out change benches no one and its claim is closed; the newer change answers."""
    swap["stored"] = {WEMBY: "available"}
    out = change(at="2026-12-10T22:40:00+00:00")
    back = change(verdict="available", previous_verdict="out", at="2026-12-10T22:55:00+00:00")
    req = EventsReq(events=[reaction(1, out), reaction(2, back)])

    resp = asyncio.run(event_jobs.late_scratch(req))

    assert resp.status == ApiStatus.SUCCESS and resp.data.superseded == 1
    assert [(r.player_id, r.verdict) for r in swap["reacted"]] == [(WEMBY, "available")]
    assert swap["claims"][(1, f"{WEMBY}:2026-12-10")] == "answered"


def test_a_change_another_call_still_holds_is_sent_again_not_counted_answered(swap):
    swap["claims"][(1, f"{WEMBY}:2026-12-10")] = "claimed"   # mid-answer elsewhere, lease not run out
    req = EventsReq(events=[reaction(1, change(), change(pid=7))])

    resp = asyncio.run(event_jobs.late_scratch(req))

    assert resp.status == ApiStatus.SERVER_ERROR and resp.data.busy == 1
    assert [r.player_id for r in swap["reacted"]] == [7]


def test_a_team_whose_board_could_not_be_read_is_answered_on_the_next_pass_alone(swap):
    """ESPN failed one team's read: the teams answered keep their answers (no second swap or email),
    the change is sent again, and the next pass answers only the team that failed."""
    swap["teams"] = [
        LineupReactTeam(team_id=21, user_id=11, level="act", outcome="applied", moves=[MOVE]),
        LineupReactTeam(team_id=22, user_id=12, level="notify", outcome="planned", moves=[MOVE]),
        LineupReactTeam(team_id=23, user_id=13, level="act", outcome="failed", reason="read_failed"),
    ]
    req = EventsReq(events=[reaction(1, change())])

    first = asyncio.run(event_jobs.late_scratch(req))

    assert first.status == ApiStatus.SERVER_ERROR and first.data.answered == []
    assert swap["mailed"] == [(WEMBY, 21), (WEMBY, 22)]
    assert swap["released"] == [(1, f"{WEMBY}:2026-12-10")]

    swap["teams"][2] = LineupReactTeam(team_id=23, user_id=13, level="act", outcome="applied", moves=[MOVE])
    second = asyncio.run(event_jobs.late_scratch(req))

    assert second.status == ApiStatus.SUCCESS
    assert swap["skipped"][1] == frozenset({21, 22})
    assert swap["mailed"] == [(WEMBY, 21), (WEMBY, 22), (WEMBY, 23)]
    assert [(a.teams, a.applied, a.emailed) for a in second.data.answered] == [(1, 1, 1)]
    assert swap["claims"][(1, f"{WEMBY}:2026-12-10")] == "answered"


def test_a_failed_read_is_final_once_the_game_day_is_over(swap):
    swap["today"] = date(2026, 12, 11)
    swap["teams"] = [LineupReactTeam(team_id=23, user_id=13, level="act", outcome="failed", reason="read_failed")]

    resp = asyncio.run(event_jobs.late_scratch(EventsReq(events=[reaction(1, change())])))

    assert resp.status == ApiStatus.SUCCESS and [a.teams for a in resp.data.answered] == [1]
    assert swap["released"] == []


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

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(event_jobs, "run_db", run_db)
    monkeypatch.setattr(event_jobs, "recipient", lambda user_id, team_id: ("user", "team", "prefs"))
    monkeypatch.setattr(event_jobs, "NotificationService", Notifier)
    req = event_jobs._request(change())
    team = LineupReactTeam(team_id=21, user_id=11, level="notify", outcome="planned", moves=[MOVE],
                           player_name="Victor Wembanyama", reason="tier_a_bench")

    assert asyncio.run(event_jobs._send(req, team)) is True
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

    monkeypatch.setattr(event_jobs, "run_db", run_db)
    monkeypatch.setattr(event_jobs, "recipient", lambda user_id, team_id: None)
    team = LineupReactTeam(team_id=21, user_id=11, level="act", outcome="applied", moves=[MOVE])
    assert asyncio.run(event_jobs._send(event_jobs._request(change()), team)) is False
    assert seen == ["event_jobs.recipient"]
