"""
services/clock_jobs.py: cron-runner's scheduled-pickups tick (the trigger runner's step 3), with the
emails the data platform's scheduled_pickups pipeline used to send. The database calls, the run and the
sends are stubbed.
"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from schemas.common import ApiStatus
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
    state = {"due": True, "runs": [], "mailed": [], "fail": set(), "gone": set(), "results": [], "lanes": []}

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def execute_due(req):
        state["runs"].append(req.limit)
        return PickupExecuteResp(status=ApiStatus.SUCCESS, message=f"{len(state['results'])} pickup(s) attempted",
                                 data=PickupExecuteData(due=len(state["results"]), results=state["results"],
                                                        lanes=state["lanes"]))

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


def test_an_idle_minute_is_one_query(tick):
    tick["due"] = False
    resp = asyncio.run(clock_jobs.pickups(4))

    assert resp.status == ApiStatus.SUCCESS and resp.data.ran is False
    assert tick["runs"] == [] and tick["mailed"] == []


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


def test_a_run_that_raises_fails_the_tick(tick, monkeypatch):
    async def broken(req):
        raise RuntimeError("database gone")
    monkeypatch.setattr(pickup_service.ScheduledPickupService, "execute_due", staticmethod(broken))

    with pytest.raises(RuntimeError):
        asyncio.run(clock_jobs.pickups(4))
    assert tick["mailed"] == []
