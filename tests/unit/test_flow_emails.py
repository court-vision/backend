"""
services/moves/flow_emails.py: who hears what became of a pickup or a lane's decision. The team's
query is stubbed, and the notification service stands in for itself.
"""

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from schemas.scheduled_pickup import LaneNotice, PickupLane, PickupResult, ScheduledPickupPlayer
from services.moves import flow_emails
from tests.notifier_standin import stand_in

WEMBY = ScheduledPickupPlayer(player_id=5104157, name="Victor Wembanyama", team="SAS", nba_player_id=1641705)
HOLDER = ScheduledPickupPlayer(player_id=4278073, name="Keldon Johnson", team="SAS")


def result(outcome, *, lane=None, **extra):
    return PickupResult(pickup_id=1, team_id=21, user_id=11, team_name="Minomjep", outcome=outcome, add=WEMBY,
                        nba_date=date(2026, 12, 12), scoring_period_id=55, lane=lane, **extra)


def notice(notify="email", action="paused"):
    return LaneNotice(lane_id=7, team_id=21, user_id=11, team_name="Minomjep", notify=notify, action=action,
                      reason="holder_gone", holder=HOLDER, nba_date=date(2026, 12, 12))


@pytest.fixture
def notifier(monkeypatch):
    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(flow_emails, "run_db", run_db)
    monkeypatch.setattr(flow_emails, "_team", lambda team_id: SimpleNamespace(
        team_id=team_id, league_info=json.dumps({"team_name": "Minomjep"})))
    return stand_in(monkeypatch)


@pytest.mark.unit
@pytest.mark.parametrize("outcome", ["executed", "skipped", "failed", "expired"])
def test_a_settled_pickup_is_told_once_by_its_outcome(notifier, outcome):
    lane = PickupLane(lane_id=4, notify="email", projected=HOLDER, why="as_projected")
    assert asyncio.run(flow_emails.pickup_result(result(outcome, lane=lane, lane_id=4, seated_slot="UT")))
    (told,) = notifier.sent
    assert (told["user_id"], told["team_id"], told["kind"], told["by"]) == (11, 21, "stream_lane", "pick")
    assert told["key"] == f"backend/pickup/1/{outcome}"
    assert "Victor Wembanyama" in told["title"] + told["body"] and "Minomjep" in told["body"]


@pytest.mark.unit
def test_a_pickup_of_no_lane_goes_by_the_pick_for_scheduled_pickups(notifier):
    assert asyncio.run(flow_emails.pickup_result(result("executed")))
    assert notifier.sent[0]["kind"] == "scheduled_pickup"


@pytest.mark.unit
def test_a_deferred_pickup_and_a_desk_only_lane_are_quiet(notifier):
    assert not asyncio.run(flow_emails.pickup_result(result("deferred")))
    assert not asyncio.run(flow_emails.pickup_result(result("executed", lane=PickupLane(lane_id=3, notify="desk"))))
    assert not asyncio.run(flow_emails.lane_notice(notice(notify="desk", action="blocked")))
    assert notifier.sent == []


@pytest.mark.unit
def test_a_lane_that_pauses_twice_in_a_day_is_told_twice(notifier):
    assert asyncio.run(flow_emails.lane_notice(notice())) and asyncio.run(flow_emails.lane_notice(notice()))
    first, second = notifier.sent
    assert first["kind"] == "stream_lane" and "Keldon Johnson" in first["body"]
    assert first["key"].startswith("backend/lane/7/") and first["key"] != second["key"]


@pytest.mark.unit
def test_an_alert_that_does_not_go_fails_nothing(notifier, monkeypatch):
    told = lambda: asyncio.run(flow_emails.pickup_result(result("executed")))
    notifier.failures = [422]
    assert told() is False
    notifier.off = {"scheduled_pickup"}
    assert told() is False              # picked Off: nothing went
    notifier.off = set()
    monkeypatch.setattr(flow_emails.notifications, "scheduled_pickup", lambda team, result: 1 / 0)
    assert told() is False
    monkeypatch.setattr(flow_emails, "_team", lambda team_id: None)
    assert asyncio.run(flow_emails.lane_notice(notice())) is False
    assert len(notifier.requests) == 2
