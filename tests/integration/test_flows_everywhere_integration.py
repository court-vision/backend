"""
Integration: migration 0081 (every pickup, stream lane and ask timed by the flows service, step 3 of
Backboard row `restate-flows`), the Lane object's steps and the flows service's list of timers, against
the real schema.

No row records a due event any more; what is waiting is read by `services/flow_timers.py` instead, one
timer per pickup and one per team's lanes and asks. Rolling 0081 back puts every waiting row on the bus
again, at its time.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.settings import settings
from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.autopilot import AiAsk
from db.models.scheduled_pickups import ScheduledPickup
from db.models.stream_lanes import StreamLane, StreamLaneEvent
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import ChangeLane, LanePlan, StartLane
from services import flow_timers, flows_client, lane_flow, pickup_flow
from services import scheduled_pickup_service as pickups
from services import stream_lane_service as lanes
from services.ai import asks

pytestmark = [pytest.mark.integration]

DAY = date(2026, 12, 23)
PROJECTION = {"as_of": "2026-12-22T12:00:00+00:00", "days": [], "value": 40.0, "hold_value": 36.0, "gain": 4.0,
              "adds": 1, "rehold_after": 0}
WEMBY, HOLDER, OTHER = 5104157, 4594268, 6450
FORWARD = (Path(MIGRATIONS_DIR) / "0081__asks_and_lanes_in_flows.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0081__asks_and_lanes_in_flows.rollback.sql").read_text()


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(autouse=True)
def no_events(integration_db):
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    db.execute_sql("TRUNCATE usr.ai_asks, usr.stream_lanes, usr.scheduled_pickups RESTART IDENTITY CASCADE")
    yield


@pytest.fixture
def user(integration_db):
    return User.create(email="flows3@courtvision.dev", clerk_user_id="user_flows3", created_at=_now())


def _team(user, name="Minomjep"):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))


@pytest.fixture
def team(user):
    return _team(user)


def _pickup(user, team, at, add=WEMBY, **kw):
    fields = dict(user=user.user_id, team=team.team_id, add_player_id=add, add_name="Victor Wembanyama",
                  scoring_period_id=64, nba_date=DAY, not_before_at=at, deadline_at=at + timedelta(days=1),
                  status="pending", created_at=_now(), updated_at=_now())
    return ScheduledPickup.create(**{**fields, **kw})


def _lane(user, team, at, holder=HOLDER, **kw):
    fields = dict(user=user.user_id, team=team.team_id, holder_player_id=holder, holder_name="Anthony Edwards",
                  original_player_id=holder, original_name="Anthony Edwards", start_period=64, end_period=70,
                  end_date=DAY + timedelta(days=6), next_period=64, next_decision_at=at, created_at=_now(),
                  updated_at=_now())
    return StreamLane.create(**{**fields, **kw})


def _ask(user, team, at, state="pending"):
    return AiAsk.create(user_id=user.user_id, team_id=team.team_id, what="Start Wemby if he plays", due_at=at,
                        state=state, created_at=_now(), updated_at=_now())


def _due():
    """{(kind, row id): due_at} of the unhandled due events of the pickups, lanes and asks."""
    rows = db.execute_sql(
        "SELECT e.kind, e.keys, e.due_at FROM ops.events e WHERE e.kind IN ('pickup.due', 'lane.due', 'ask.due') "
        "AND NOT EXISTS (SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id)").fetchall()
    return {(kind, next(iter(keys.values()))[0]): at for kind, keys, at in rows}


# ---- the timers and the migration --------------------------------------------------------------


def test_the_timers_are_the_waiting_pickups_and_each_teams_soonest_lane_and_ask(user, team):
    other, now = _team(user, "Other"), _now()
    waiting = _pickup(user, team, now + timedelta(hours=2))
    retry = _pickup(user, team, now - timedelta(hours=1), add=OTHER, next_attempt_at=now + timedelta(minutes=10))
    _pickup(user, team, now, add=3, status="executed")
    _lane(user, team, now + timedelta(hours=3))
    _lane(user, team, now + timedelta(hours=1), holder=OTHER)
    _lane(user, other, now, status="paused")
    _ask(user, other, now + timedelta(hours=5))
    _ask(user, other, now + timedelta(hours=4))
    _ask(user, team, now, state="cancelled")
    got = {(t.object, t.key): t.due_at for t in run(flow_timers.timers()).timers}
    # The daily sweep of old question texts has no row (services/retention_flow.py).
    assert now < got.pop(("Calendar", "question-retention")) <= now + timedelta(days=1)
    assert got == {("Pickup", str(waiting.id)): now + timedelta(hours=2),
                   ("Pickup", str(retry.id)): now + timedelta(minutes=10),
                   ("Lane", str(team.team_id)): now + timedelta(hours=1),
                   ("Ask", str(other.team_id)): now + timedelta(hours=4)}
    assert _due() == {}


def test_0081_rollback_puts_what_waits_back_on_the_bus_and_forward_takes_it_off(user, team):
    now = _now()
    pickup = _pickup(user, team, now + timedelta(hours=2), timed_by="restate")
    lane, ask = _lane(user, team, now + timedelta(hours=3)), _ask(user, team, now + timedelta(hours=4))
    assert _due() == {}
    db.execute_sql(ROLLBACK)
    assert _due() == {("pickup.due", pickup.id): now + timedelta(hours=2), ("lane.due", lane.id): now + timedelta(hours=3),
                      ("ask.due", ask.id): now + timedelta(hours=4)}
    db.execute_sql(FORWARD)
    assert _due() == {} and ScheduledPickup.get_by_id(pickup.id).timed_by == "restate"
    lane.next_decision_at = now + timedelta(hours=5)
    lane.save()
    assert _due() == {}


# ---- the Lane object's steps --------------------------------------------------------------------


def _start(user, team, **kw):
    now = _now()
    fields = dict(lane_id=lanes._next_lane_id(), user_id=user.user_id, team_id=team.team_id, holder_player_id=HOLDER,
                  holder_name="Anthony Edwards", holder_team="MIN", start_period=64, end_period=70, start_date=DAY,
                  end_date=DAY + timedelta(days=6), first_decision_at=now + timedelta(hours=1), notify="email",
                  projection=PROJECTION, reason=None, detail=None, others=[],
                  good_until=now + timedelta(seconds=13))
    return StartLane(**{**fields, **kw})


def _change(team, lane_id, **kw):
    return ChangeLane(**{**dict(lane_id=lane_id, team_id=team.team_id, good_until=_now() + timedelta(seconds=13)), **kw})


def test_a_start_stores_the_lane_once_and_says_when_its_first_decision_is_due(user, team):
    first = _lane(user, team, _now() + timedelta(hours=9), holder=OTHER)
    req = _start(user, team, others=[LanePlan(lane_id=first.id, attempts=0, projection={"lanes": 2})])
    for _ in range(2):
        got = run(lane_flow.start_step(team.team_id, req))
        assert (got.outcome, got.due_at, got.timed, got.lane["id"]) == ("stored", req.first_decision_at, [], req.lane_id)
    assert StreamLaneEvent.select().where(StreamLaneEvent.lane == req.lane_id).count() == 1
    assert StreamLane.get_by_id(first.id).projection == {"lanes": 2}
    assert run(lane_flow.start_step(team.team_id, _start(user, team))).outcome == "exists"
    late = _start(user, team, holder_player_id=99, good_until=_now() - timedelta(seconds=1))
    assert run(lane_flow.start_step(team.team_id, late)).outcome == "late"
    assert StreamLane.get_or_none(StreamLane.id == late.lane_id) is None


def test_a_pause_cancels_the_lanes_pickup_names_it_and_says_what_is_left(user, team):
    now = _now()
    paused = _lane(user, team, now + timedelta(hours=1), next_period=65)
    kept = _lane(user, team, now + timedelta(hours=3), holder=OTHER)
    pickup = _pickup(user, team, now + timedelta(hours=2), lane_id=paused.id)
    waiting = _pickup(user, team, now + timedelta(hours=4), add=77, lane_id=kept.id)
    for dropped in ([pickup.id], []):              # the second time the step finds the lane already paused
        got = run(lane_flow.change_step(team.team_id, _change(team, paused.id, status="paused")))
        assert (got.outcome, got.due_at, got.dropped) == ("changed", kept.next_decision_at, dropped)
        assert [(t.pickup_id, t.due_at) for t in got.timed] == [(waiting.id, now + timedelta(hours=4))]
    assert ScheduledPickup.get_by_id(pickup.id).status == "cancelled"
    assert run(lane_flow.change_step(team.team_id + 1000, _change(team, paused.id, status="paused"))).outcome == "not_found"


def test_writes_off_a_look_pushes_the_teams_lanes_back(user, team, monkeypatch):
    monkeypatch.setattr(settings, "roster_writes_enabled", False)
    lane = _lane(user, team, _now() - timedelta(minutes=1))
    got = run(lane_flow.decide(team.team_id))
    stored = StreamLane.get_by_id(lane.id)
    assert got.outcome == "looked" and stored.reason == "writes_disabled" and got.due_at == stored.next_decision_at
    assert got.due_at > _now() + lanes.RETRY - timedelta(minutes=1)


def test_a_look_that_changed_nothing_waits_a_moment_before_the_next(user, team, monkeypatch):
    async def nothing(now, team_id):
        return []
    monkeypatch.setattr(settings, "roster_writes_enabled", True)
    monkeypatch.setattr(lanes.StreamLaneService, "decide_due", staticmethod(nothing))
    _lane(user, team, _now() - timedelta(minutes=1))
    got = run(lane_flow.decide(team.team_id))
    assert _now() < got.due_at <= _now() + lane_flow.LOOK_FLOOR + timedelta(seconds=2)


def test_a_claimed_pickup_is_due_when_its_lease_ends(user, team):
    now = _now()
    lane = _lane(user, team, now + timedelta(hours=1))
    pickup = _pickup(user, team, now - timedelta(minutes=1), lane_id=lane.id)
    pickups._claim_due(now, pickup.id)
    _, waiting = lanes._lane_timers(team.team_id, now)
    assert waiting == [(pickup.id, now + pickups.LEASE)]


def test_one_of_a_teams_pickups_is_attempted_at_a_time(user, team):
    """Two at once would read the same board and pick the same seat."""
    now, other = _now(), _team(user, "Other")
    first, second = _pickup(user, team, now - timedelta(minutes=1)), _pickup(user, team, now, add=OTHER)
    elsewhere = _pickup(user, other, now)
    assert pickups._claim_due(now, first.id).id == first.id
    assert pickups._claim_due(now, second.id) is None and ScheduledPickup.get_by_id(second.id).attempts == 0
    assert pickups._claim_due(now, elsewhere.id).id == elsewhere.id           # another team's isn't held up
    pickups._defer_row(first.id, 1, now, now + timedelta(minutes=2), "espn_unavailable", None, None)
    assert pickups._claim_due(now, second.id).id == second.id                 # the first is through
    # An attempt that died holds the team only until its lease ends
    later = now + pickups.LEASE + timedelta(seconds=1)
    assert pickups._claim_due(later, first.id).id == first.id


def test_a_pickup_held_up_by_the_teams_other_one_looks_again_soon_not_at_once(user, team, monkeypatch):
    monkeypatch.setattr(settings, "roster_writes_enabled", True)
    now = _now()
    first, second = _pickup(user, team, now - timedelta(minutes=1)), _pickup(user, team, now, add=OTHER)
    pickups._claim_due(now, first.id)
    got = run(pickup_flow.attempt(second.id))
    assert got.outcome == "waiting"
    assert _now() + timedelta(seconds=2) < got.due_at <= _now() + pickup_flow.TEAM_BUSY + timedelta(seconds=2)


def test_a_command_that_waited_for_the_database_past_its_time_writes_nothing(user, team):
    """The step checked the time, then waited for the team's lock: its caller has been told it didn't happen."""
    past, now = _now() - timedelta(seconds=1), _now()
    late = _start(user, team, good_until=past)
    with pytest.raises(flows_client.TooLate):
        lanes._insert_lane(dict(id=late.lane_id, user=user.user_id, team=team.team_id, holder_player_id=HOLDER,
                                holder_name="x", original_player_id=HOLDER, original_name="x", start_period=64,
                                end_period=70, end_date=DAY, next_period=64, created_at=now, updated_at=now),
                           dict(action="started"), good_until=past)
    lane = _lane(user, team, None, status="paused")
    with pytest.raises(flows_client.TooLate):
        lanes._lane_step(lane.id, None, now, {"status": "active"}, dict(action="resumed"), past)
    with pytest.raises(flows_client.TooLate):
        run(asks.admit(900, user.user_id, team.team_id, None, "Start Wemby", now, now, past))
    assert StreamLane.get_by_id(lane.id).status == "paused" and StreamLaneEvent.select().count() == 0
    assert AiAsk.select().count() == 0 and StreamLane.select().count() == 1
