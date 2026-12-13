"""
services/clock_jobs.py: cron-runner's scheduled-pickups run (the trigger runner's steps 3 and 4: the due
events name the rows, a hand call looks for them), with the emails the data platform's scheduled_pickups
pipeline used to send. The database calls, the run and the sends are stubbed.
"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from schemas.common import ApiStatus
from schemas.events import EventIn, EventsReq
from schemas.scheduled_pickup import (
    LaneNotice, PickupExecuteData, PickupExecuteResp, PickupLane, PickupResult, ScheduledPickupPlayer,
)
from services import clock_jobs
from services import scheduled_pickup_service as pickup_service
from services.notification_service import NotificationResult

WEMBY = ScheduledPickupPlayer(player_id=5104157, name="Victor Wembanyama", team="SAS", nba_player_id=1641705)
HOLDER = ScheduledPickupPlayer(player_id=4278073, name="Keldon Johnson", team="SAS")


def result(pickup_id, outcome, *, team_id=21, lane=None, **extra):
    return PickupResult(pickup_id=pickup_id, team_id=team_id, user_id=11, team_name="Minomjep", outcome=outcome,
                        add=WEMBY, nba_date=date(2026, 12, 12), scoring_period_id=55, lane=lane, **extra)


def notice(lane_id, notify="email", action="paused"):
    return LaneNotice(lane_id=lane_id, team_id=21, user_id=11, team_name="Minomjep", notify=notify, action=action,
                      reason="holder_gone", holder=HOLDER, nba_date=date(2026, 12, 12))


@pytest.fixture
def tick(monkeypatch):
    """The gate, the run and the emails, stubbed: what ran and who was mailed."""
    state = {"due": True, "runs": [], "asked": [], "mailed": [], "fail": set(), "gone": set(), "results": [],
             "lanes": [], "requeued": 0}

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def execute_due(req):
        state["runs"].append(req.limit)
        state["asked"].append((req.pickup_ids, req.lane_ids))
        return PickupExecuteResp(status=ApiStatus.SUCCESS, message=f"{len(state['results'])} pickup(s) attempted",
                                 data=PickupExecuteData(due=len(state["results"]), results=state["results"],
                                                        lanes=state["lanes"], requeued=state["requeued"]))

    def recipient(user_id, team_id):
        return None if team_id in state["gone"] else ("user", SimpleNamespace(team_id=team_id), "prefs")

    def sender(kind):
        def send(user, team, body, prefs=None):
            state["mailed"].append((kind, team.team_id, body))
            key = body.get("pickup_id", body.get("lane_id"))
            return NotificationResult(success=key not in state["fail"], error="resend 500" if key in state["fail"] else None)
        return send

    monkeypatch.setattr(clock_jobs, "run_db", run_db)
    monkeypatch.setattr(clock_jobs, "pickups_due", lambda: state["due"])
    monkeypatch.setattr(clock_jobs, "recipient", recipient)
    monkeypatch.setattr(pickup_service.ScheduledPickupService, "execute_due", staticmethod(execute_due))
    monkeypatch.setattr(clock_jobs.NotificationService, "__init__", lambda self: None)
    monkeypatch.setattr(clock_jobs.NotificationService, "send_scheduled_pickup_result", lambda self, *a, **k: sender("pickup")(*a, **k))
    monkeypatch.setattr(clock_jobs.NotificationService, "send_stream_lane_notice", lambda self, *a, **k: sender("lane")(*a, **k))
    return state


def due(event_id, kind, **keys):
    return EventIn(id=event_id, kind=kind, keys=keys)


def test_a_hand_call_with_nothing_due_is_one_query(tick):
    tick["due"] = False
    resp = asyncio.run(clock_jobs.pickups(4))

    assert resp.status == ApiStatus.SUCCESS and resp.data.ran is False
    assert tick["runs"] == [] and tick["mailed"] == []


def test_a_hand_call_with_a_row_due_runs_every_due_row(tick):
    resp = asyncio.run(clock_jobs.pickups(4))

    assert tick["runs"] == [4] and tick["asked"] == [(None, None)] and resp.data.ran is True
    assert resp.data.events == 0


def test_due_events_name_the_rows_and_lanes_the_run_takes(tick):
    tick["due"] = False          # the hand call's gate is not asked: the events are the trigger
    tick["requeued"] = 1
    req = EventsReq(events=[due(1, "pickup.due", pickups=[7]), due(2, "lane.due", lanes=[3]),
                            due(3, "pickup.due", pickups=[9, 7]), due(4, "news.stored", items=[5]),
                            due(5, "pickup.due", pickups="7"), due(6, "pickup.due", pickups=[True, -2, 11])])

    resp = asyncio.run(clock_jobs.pickups(4, req))

    assert tick["asked"] == [([7, 9, 11], [3])]                  # once each, in order; other kinds and shapes left
    assert resp.data.ran is True and resp.data.events == 6 and resp.data.requeued == 1


def test_events_that_name_nothing_run_nothing(tick):
    resp = asyncio.run(clock_jobs.pickups(4, EventsReq(events=[due(1, "news.stored", items=[5])])))

    assert resp.data.ran is False and resp.data.events == 1 and tick["runs"] == []


def test_events_naming_more_rows_than_a_run_takes_are_refused_before_the_run(tick):
    from core.errors import BadRequestError
    from schemas.scheduled_pickup import MAX_NAMED

    req = EventsReq(events=[due(1, "pickup.due", pickups=list(range(1, MAX_NAMED + 2)))])
    with pytest.raises(BadRequestError) as err:
        asyncio.run(clock_jobs.pickups(4, req))
    assert err.value.error_code == "PICKUP_EVENTS_TOO_MANY" and tick["runs"] == []

    # The most a run takes still runs
    asyncio.run(clock_jobs.pickups(4, EventsReq(events=[due(1, "pickup.due", pickups=list(range(1, MAX_NAMED + 1)))])))
    assert len(tick["asked"][-1][0]) == MAX_NAMED


def test_each_settled_pickup_and_lane_notice_is_emailed_and_the_rest_wait(tick):
    desk = PickupLane(lane_id=3, notify="desk")
    emailing = PickupLane(lane_id=4, notify="email", projected=HOLDER, why="as_projected")
    tick["results"] = [result(1, "executed", seated_slot="UT", verified=True), result(2, "deferred"),
                       result(3, "executed", lane=desk), result(4, "failed", reason="refused", lane=emailing)]
    tick["lanes"] = [notice(7), notice(8, notify="desk", action="blocked")]

    resp = asyncio.run(clock_jobs.pickups(6))

    assert tick["runs"] == [6]
    assert [(kind, body.get("pickup_id", body.get("lane_id"))) for kind, _, body in tick["mailed"]] == [
        ("pickup", 1), ("pickup", 4), ("lane", 7)]
    # The bodies are what the data platform's emails read from the backend's JSON answer
    first = tick["mailed"][0][2]
    assert first["add"]["name"] == "Victor Wembanyama" and first["nba_date"] == "2026-12-12"
    assert first["seated_slot"] == "UT" and tick["mailed"][1][2]["lane"]["projected"]["name"] == "Keldon Johnson"
    assert resp.data.ran is True and resp.data.due == 4 and len(resp.data.results) == 4 and len(resp.data.lanes) == 2
    assert (resp.data.emailed, resp.data.email_failed) == (3, 0)


def test_a_failed_email_costs_only_its_own_row(tick):
    tick["results"] = [result(1, "executed", team_id=30), result(2, "expired"), result(5, "skipped")]
    tick["gone"] = {30}          # the first row's team is gone: no recipient
    tick["fail"] = {2}           # the second's send fails

    resp = asyncio.run(clock_jobs.pickups(4))

    assert [body["pickup_id"] for _, _, body in tick["mailed"]] == [2, 5]
    assert (resp.data.emailed, resp.data.email_failed) == (1, 2)


def test_a_run_that_raises_fails_the_call(tick, monkeypatch):
    async def broken(req):
        raise RuntimeError("database gone")
    monkeypatch.setattr(pickup_service.ScheduledPickupService, "execute_due", staticmethod(broken))

    with pytest.raises(RuntimeError):
        asyncio.run(clock_jobs.pickups(4))
    assert tick["mailed"] == []
