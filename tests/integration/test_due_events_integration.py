"""
Integration: migration 0069 (due events, the trigger runner's step 4) against the real schema.

A pending scheduled pickup and an active stream lane hold their due time on the bus: writing the row
records one unhandled due event (pickup.due / lane.due) at the row's time, a later write replaces it,
and a row that stops being due drops it; a handled event stays as the record of a run. The run takes
only the rows the events name (`_claim_due`, `_claim_due_lanes` with ids), and puts a named row that
is not due back on the bus (`_requeue`, `_requeue_lanes`). Plus the backfill and the rollback.
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.scheduled_pickups import ScheduledPickup
from db.models.stream_lanes import StreamLane
from db.models.teams import Team
from db.models.users import User
from services import scheduled_pickup_service as pickups
from services import stream_lane_service as lanes

pytestmark = [pytest.mark.integration]

NOW = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 14)
WEMBY, HOLDER, FA = 5104157, 4594268, 6450
# 0069's forward file, then 0077's, which redefines the pickup trigger (a row the flows service times
# has no due event): running 0069's alone would leave the old trigger for every later test.
FORWARD = (Path(MIGRATIONS_DIR) / "0069__due_events.sql").read_text() \
    + (Path(MIGRATIONS_DIR) / "0077__pickups_in_flows.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0069__due_events.rollback.sql").read_text()


@pytest.fixture(autouse=True)
def no_events(integration_db):
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    yield


@pytest.fixture
def user(integration_db):
    return User.create(email="due@courtvision.dev", clerk_user_id="user_due", created_at=datetime.utcnow())


@pytest.fixture
def team(user):
    info = {"provider": "espn", "league_id": 552315826, "team_name": "Minomjep", "year": 2027}
    added = Team.create(user_id=user.user_id, team_identifier="552315826Minomjep", league_info=json.dumps(info))
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")     # the new team's pre_game.due (0073)
    return added


def _pickup(user, team, *, add=WEMBY, not_before=NOW - timedelta(minutes=1), **kw):
    fields = dict(user=user.user_id, team=team.team_id, add_player_id=add, drop_player_id=HOLDER,
                  add_name="Victor Wembanyama", add_team="SAS", drop_name="Anthony Edwards", drop_team="MIN",
                  scoring_period_id=56, nba_date=DAY, not_before_at=not_before, deadline_at=NOW + timedelta(days=1),
                  created_at=NOW, updated_at=NOW)
    fields.update(kw)
    return ScheduledPickup.create(**fields)


def _lane(user, team, **kw):
    fields = dict(user=user.user_id, team=team.team_id, holder_player_id=HOLDER, holder_name="Anthony Edwards",
                  holder_team="MIN", original_player_id=HOLDER, original_name="Anthony Edwards", start_period=55,
                  end_period=61, end_date=date(2026, 12, 20), status="active", notify="email", next_period=56,
                  next_decision_at=NOW - timedelta(minutes=1), created_at=NOW, updated_at=NOW)
    fields.update(kw)
    return StreamLane.create(**fields)


def _events(kind=None, *, unhandled=True):
    """(id, kind, keys, due_at) of the events, oldest first."""
    sql = "SELECT e.id, e.kind, e.keys, e.due_at FROM ops.events e WHERE e.due_at IS NOT NULL"
    if kind is not None:
        sql += f" AND e.kind = '{kind}'"
    if unhandled:
        sql += " AND NOT EXISTS (SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id)"
    return db.execute_sql(sql + " ORDER BY e.id").fetchall()


def _due(kind):
    """{row id: due_at} of the unhandled due events of `kind` (one per row)."""
    key = "pickups" if kind == "pickup.due" else "lanes"
    out = {}
    for _id, _kind, keys, due_at in _events(kind):
        keys = keys if isinstance(keys, dict) else json.loads(keys)
        (row_id,) = keys[key]
        assert row_id not in out, "one unhandled due event per row"
        out[row_id] = due_at
    return out


def _handle(event_id, job="scheduled-pickups"):
    db.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, %s)", (event_id, job))


# ---- the triggers -------------------------------------------------------------------------


def test_a_pending_pickup_is_due_at_the_later_of_its_first_attempt_and_its_retry(user, team):
    row = _pickup(user, team, not_before=NOW + timedelta(hours=2))
    assert _due("pickup.due") == {row.id: NOW + timedelta(hours=2)}
    ((_, kind, keys, _),) = _events()
    assert kind == "pickup.due" and keys == {"pickups": [row.id]}

    ScheduledPickup.update(next_attempt_at=NOW + timedelta(hours=3)).where(ScheduledPickup.id == row.id).execute()
    assert _due("pickup.due") == {row.id: NOW + timedelta(hours=3)}           # replaced, not added
    ScheduledPickup.update(next_attempt_at=NOW).where(ScheduledPickup.id == row.id).execute()
    assert _due("pickup.due") == {row.id: NOW + timedelta(hours=2)}           # a retry before the first attempt waits
    assert len(_events(unhandled=False)) == 1


def test_a_settled_or_cancelled_pickup_is_due_no_more(user, team):
    executed, cancelled = _pickup(user, team), _pickup(user, team, add=FA)
    pickups._settle_row(executed.id, 0, NOW, status="executed", executed_at=NOW)
    pickups._cancel_pickup(team.team_id, cancelled.id, NOW)
    assert _due("pickup.due") == {}
    _pickup(user, team, status="executed", executed_at=NOW, add=1)          # stored settled: never due
    assert _events(unhandled=False) == []


def test_a_handled_event_stays_and_the_rows_next_time_is_a_new_one(user, team):
    row = _pickup(user, team)
    ((first, *_),) = _events()
    _handle(first)
    ScheduledPickup.update(next_attempt_at=NOW + timedelta(minutes=10)).where(ScheduledPickup.id == row.id).execute()
    assert [e[0] for e in _events(unhandled=False)][0] == first              # the record of the run stays
    assert _due("pickup.due") == {row.id: NOW + timedelta(minutes=10)}
    pickups._settle_row(row.id, 0, NOW, status="failed", reason="refused")
    assert _due("pickup.due") == {} and [e[0] for e in _events(unhandled=False)] == [first]


def test_a_write_to_other_columns_leaves_the_event(user, team):
    row = _pickup(user, team)
    before = _events()
    ScheduledPickup.update(detail="note").where(ScheduledPickup.id == row.id).execute()
    assert _events() == before


def test_an_active_lane_is_due_at_its_next_decision(user, team):
    lane = _lane(user, team, next_decision_at=NOW + timedelta(hours=1))
    assert _due("lane.due") == {lane.id: NOW + timedelta(hours=1)}
    lanes._lane_step(lane.id, None, NOW, dict(status="paused", next_decision_at=None), dict(action="paused"))
    assert _due("lane.due") == {}
    lanes._lane_step(lane.id, None, NOW, dict(status="active", next_decision_at=NOW), dict(action="resumed"))
    assert _due("lane.due") == {lane.id: NOW}
    StreamLane.update(next_decision_at=None).where(StreamLane.id == lane.id).execute()
    assert _due("lane.due") == {}
    _lane(user, team, holder_player_id=FA, status="ended", next_decision_at=None, ended_at=NOW)
    assert _due("lane.due") == {}


def test_a_claim_makes_its_lease_the_due_time_and_a_settle_ends_it(user, team):
    row = _pickup(user, team)
    (claimed,) = pickups._claim_due(NOW, None, [row.id])
    assert _due("pickup.due") == {row.id: NOW + pickups.LEASE}              # a run that dies is tried at the lease's end
    pickups._defer_row(row.id, claimed.attempts, NOW, NOW + pickups.RETRY, "waivers", None, None)
    assert _due("pickup.due") == {row.id: NOW + pickups.RETRY}
    (again,) = pickups._claim_due(NOW + pickups.RETRY, None, [row.id])
    pickups._settle_row(row.id, again.attempts, NOW, status="executed", executed_at=NOW)
    assert _due("pickup.due") == {}


# ---- named runs ----------------------------------------------------------------------------


def test_a_named_run_takes_only_the_named_rows_that_are_due(user, team):
    named, other = _pickup(user, team), _pickup(user, team, add=FA)
    early = _pickup(user, team, add=1, not_before=NOW + timedelta(hours=1))
    assert [r.id for r in pickups._claim_due(NOW, None, [named.id, early.id])] == [named.id]
    assert pickups._claim_due(NOW, None, []) == []                          # names nothing: takes nothing
    assert [r.id for r in pickups._claim_due(NOW, 4)] == [other.id]          # a hand call: every due row


def test_a_named_run_takes_the_due_pickups_of_its_lanes(user, team):
    lane = _lane(user, team)
    switch = _pickup(user, team, lane_id=lane.id, not_before=NOW)
    _pickup(user, team, add=FA)                                              # due, not named
    assert [r.id for r in pickups._claim_due(NOW, None, [], [lane.id])] == [switch.id]


def test_a_named_row_not_due_goes_back_on_the_bus_at_its_time(user, team):
    early = _pickup(user, team, not_before=NOW + timedelta(seconds=3))
    held = _pickup(user, team, add=FA)
    pickups._claim_due(NOW, None, [held.id])                                 # another run holds it
    gone = _pickup(user, team, add=1)
    pickups._settle_row(gone.id, 0, NOW, status="executed", executed_at=NOW)
    before = {e[0] for e in _events()}

    assert pickups._requeue(NOW, [early.id, held.id, gone.id], set()) == 2
    assert _due("pickup.due") == {early.id: NOW + timedelta(seconds=3), held.id: NOW + pickups.LEASE}
    assert not before & {e[0] for e in _events()}                           # new events: cron-runner sends them again
    assert pickups._requeue(NOW, [early.id], {early.id}) == 0               # claimed by the run: its own business


def test_a_named_lane_claims_its_teams_due_lanes_and_leaves_others(user, team):
    named, mate = _lane(user, team), _lane(user, team, holder_player_id=FA)
    other_team = Team.create(user_id=user.user_id, team_identifier="x2", league_info="{}")
    elsewhere = _lane(user, other_team)
    claimed = lanes._claim_due_lanes(NOW, None, [named.id])
    assert sorted(r.id for r in claimed) == sorted([named.id, mate.id]) and elsewhere.id not in {r.id for r in claimed}
    assert _due("lane.due")[named.id] == NOW + lanes.LEASE
    assert lanes._claim_due_lanes(NOW, None, []) == []


def test_named_lanes_not_claimed_are_put_back(user, team):
    running = _lane(user, team)
    lanes._claim_due_lanes(NOW, None, [running.id])                          # a decision is going for the team
    started = _lane(user, team, holder_player_id=FA)                         # due, but its team is busy
    later = _lane(user, team, holder_player_id=1, next_decision_at=NOW + timedelta(seconds=2))
    assert lanes._claim_due_lanes(NOW, None, [started.id, later.id]) == []
    assert lanes._requeue_lanes(NOW, [started.id, later.id], set()) == 2
    stored = StreamLane.get_by_id(started.id)
    assert stored.next_decision_at == NOW + lanes.LEASE                      # when the running decision's lease ends
    assert _due("lane.due")[started.id] == NOW + lanes.LEASE
    assert _due("lane.due")[later.id] == NOW + timedelta(seconds=2)


# ---- the migration ---------------------------------------------------------------------------


def test_the_backfill_records_what_is_pending_and_active_once(user, team):
    row, lane = _pickup(user, team), _lane(user, team)
    _pickup(user, team, add=FA, status="executed", executed_at=NOW)
    db.execute_sql(FORWARD)                                                  # as on the day it is applied
    assert _due("pickup.due") == {row.id: row.not_before_at}
    assert _due("lane.due") == {lane.id: lane.next_decision_at}


def test_0069_rollback_and_forward(user, team):
    row = _pickup(user, team)
    db.execute_sql(ROLLBACK)
    cols = {r[0] for r in db.execute_sql(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'ops' AND table_name = 'events'")}
    assert "due_at" not in cols
    ScheduledPickup.update(next_attempt_at=NOW).where(ScheduledPickup.id == row.id).execute()   # no trigger left
    assert db.execute_sql("SELECT count(*) FROM ops.events").fetchone()[0] == 0
    db.execute_sql(FORWARD)
    assert _due("pickup.due") == {row.id: NOW}                              # its retry, written meanwhile
