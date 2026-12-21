"""
Integration: migration 0077 (pickups timed by the flows service on Restate, step 1 of Backboard row
`restate-flows`) and the Pickup object's step functions against the real schema.

A row the Pickup object stores (timed_by restate) records no due event, and the executor's runs
(claim, requeue, release, the hand call's check) leave it alone; the object's own attempt claims it.
The write step is an upsert by the id the backend took from the sequence, so a rerun returns the row
it stored. Flipping a pending row back to the events records its due event; so does the rollback.
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.scheduled_pickups import ScheduledPickup
from db.models.teams import Team
from db.models.users import User
from schemas.scheduled_pickup import PickupFlowWriteReq
from services import clock_jobs, pickup_flow
from services import scheduled_pickup_service as pickups

pytestmark = [pytest.mark.integration]

NOW = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 22)
WEMBY, HOLDER = 5104157, 4594268
FORWARD = (Path(MIGRATIONS_DIR) / "0077__pickups_in_flows.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0077__pickups_in_flows.rollback.sql").read_text()


@pytest.fixture(autouse=True)
def no_events(integration_db):
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    yield


@pytest.fixture
def user(integration_db):
    return User.create(email="flows@courtvision.dev", clerk_user_id="user_flows", created_at=datetime.utcnow())


@pytest.fixture
def team(user):
    info = {"provider": "espn", "league_id": 552315826, "team_name": "Minomjep", "year": 2027}
    added = Team.create(user_id=user.user_id, team_identifier="552315826Minomjep", league_info=json.dumps(info))
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")     # the new team's pre_game.due (0073)
    return added


def _req(user, team, **kw):
    fields = dict(user_id=user.user_id, team_id=team.team_id, add_player_id=WEMBY, drop_player_id=HOLDER,
                  add_name="Victor Wembanyama", add_team="SA", drop_name="Anthony Edwards", drop_team="MIN",
                  scoring_period_id=62, nba_date=DAY, not_before_at=NOW - timedelta(minutes=1),
                  deadline_at=NOW + timedelta(days=1))
    fields.update(kw)
    return PickupFlowWriteReq(**fields)


def _pickup_due():
    """{row id: due_at} of the unhandled pickup.due events."""
    out = {}
    for keys, due_at in db.execute_sql(
            "SELECT e.keys, e.due_at FROM ops.events e WHERE e.kind = 'pickup.due' AND NOT EXISTS "
            "(SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id) ORDER BY e.id").fetchall():
        keys = keys if isinstance(keys, dict) else json.loads(keys)
        (row_id,) = keys["pickups"]
        out[row_id] = due_at
    return out


def _any_due_by_the_hand_calls_check() -> bool:
    return bool(db.execute_sql(clock_jobs.DUE_PICKUPS_SQL).fetchone()[0])


def test_0077_is_applied_by_the_chain(integration_db):
    ids = {r[0] for r in db.execute_sql("SELECT migration_id FROM public._yoyo_migration").fetchall()}
    assert "0077__pickups_in_flows" in ids


def test_a_row_the_object_stores_records_no_due_event_and_the_executor_leaves_it(user, team):
    pickup_id = pickup_flow._next_id()
    row = pickup_flow._store(pickup_id, _req(user, team), NOW)
    assert (row.id, row.timed_by, row.status) == (pickup_id, "restate", "pending")
    assert _pickup_due() == {}

    assert pickups._claim_due(NOW, 10) == []                                  # a run with no names
    assert pickups._claim_due(NOW, None, [pickup_id]) == []                   # a run naming it
    assert pickups._requeue(NOW, [pickup_id], set()) == 0
    assert pickups._release_due(NOW, NOW + pickups.RETRY) == 0
    assert not _any_due_by_the_hand_calls_check()
    assert _pickup_due() == {}

    (claimed,) = pickups._claim_due(NOW, None, [pickup_id], (), pickups.RESTATE)   # the object's own attempt
    assert claimed.id == pickup_id and claimed.attempts == 1 and claimed.reason == pickups.IN_PROGRESS
    assert pickup_flow.due_at(claimed) == NOW + pickups.LEASE
    assert _pickup_due() == {}                                                # its lease is no due event either


def test_the_write_step_is_an_upsert_by_id_and_refuses_a_second_pending_pickup(user, team):
    pickup_id = pickup_flow._next_id()
    first = pickup_flow._store(pickup_id, _req(user, team), NOW)
    again = pickup_flow._store(pickup_id, _req(user, team, add_name="changed"), NOW + timedelta(seconds=5))
    assert again.id == first.id and again.add_name == "Victor Wembanyama"     # a rerun returns what it stored
    assert ScheduledPickup.select().where(ScheduledPickup.add_player_id == WEMBY).count() == 1
    with pytest.raises(pickups.ScheduledPickupDuplicate):                     # one pending row per team and player
        pickup_flow._store(pickup_flow._next_id(), _req(user, team), NOW)
    nxt = pickup_flow._next_id()
    assert nxt > pickup_id
    plain = ScheduledPickup.create(user=user.user_id, team=team.team_id, add_player_id=6450, add_name="Kawhi Leonard",
                                   scoring_period_id=62, nba_date=DAY, not_before_at=NOW, created_at=NOW,
                                   updated_at=NOW)
    assert plain.id > nxt and plain.timed_by == "events"                     # the sequence is shared
    assert _pickup_due() == {plain.id: NOW}


def test_a_lost_answer_keeps_a_write_that_got_in(user, team):
    pickup_id = pickup_flow._next_id()
    stored = pickup_flow._store(pickup_id, _req(user, team), NOW)
    settled = pickup_flow._settle(pickup_id, _req(user, team), NOW + timedelta(seconds=15))
    assert (settled.id, settled.status, settled.reason) == (stored.id, "pending", None)
    assert ScheduledPickup.select().where(ScheduledPickup.id == pickup_id).count() == 1 and _pickup_due() == {}


def test_a_lost_answer_before_the_write_leaves_a_cancelled_row_the_write_keeps(user, team):
    pickup_id = pickup_flow._next_id()
    settled = pickup_flow._settle(pickup_id, _req(user, team), NOW)
    assert (settled.status, settled.reason, settled.timed_by) == ("cancelled", "flows_unavailable", "restate")
    late = pickup_flow._store(pickup_id, _req(user, team), NOW + timedelta(seconds=30))   # Restate's write, late
    assert (late.id, late.status) == (pickup_id, "cancelled") and pickup_flow._same(late, _req(user, team))
    assert pickup_flow.due_at(late) is None and _pickup_due() == {}                      # nothing to time
    again = pickup_flow._store(pickup_flow._next_id(), _req(user, team), NOW)             # the player is free to pick up
    assert again.status == "pending"


def test_the_steps_only_touch_the_pilots_rows_and_ids(user, team):
    """`write` takes only an id the sequence handed out; `attempt`'s read finds only object rows; a drop
    of a player an active stream lane holds is refused at the write, as at the desk."""
    from db.models.stream_lanes import StreamLane

    handed = pickup_flow._next_id()
    assert pickup_flow._handed_out(handed) and not pickup_flow._handed_out(handed + 1000)
    plain = ScheduledPickup.create(user=user.user_id, team=team.team_id, add_player_id=6450, add_name="Kawhi Leonard",
                                   scoring_period_id=62, nba_date=DAY, not_before_at=NOW, created_at=NOW,
                                   updated_at=NOW)
    assert pickup_flow._get(plain.id) is None                                 # an event-timed row: not the object's
    stored = pickup_flow._store(handed, _req(user, team), NOW)
    assert pickup_flow._get(handed).id == stored.id

    StreamLane.create(user=user.user_id, team=team.team_id, holder_player_id=HOLDER, holder_name="Anthony Edwards",
                      original_player_id=HOLDER, original_name="Anthony Edwards", start_period=62, end_period=68,
                      end_date=DAY + timedelta(days=6), next_period=62)
    with pytest.raises(pickups.ScheduledPickupInvalid):
        pickup_flow._store(pickup_flow._next_id(), _req(user, team, add_player_id=6450 + 1), NOW)
    assert pickup_flow._store(handed, _req(user, team), NOW).id == handed      # a rerun of a stored write still answers


def test_a_cancel_and_the_timed_by_lookup_on_an_object_row(user, team):
    pickup_id = pickup_flow._next_id()
    pickup_flow._store(pickup_id, _req(user, team), NOW)
    assert pickups._timed_by(team.team_id, pickup_id) == "restate"
    assert pickups._timed_by(team.team_id + 1000, pickup_id) is None
    prior, row = pickups._cancel_pickup(team.team_id, pickup_id, NOW)
    assert (prior, row.status) == ("pending", "cancelled") and _pickup_due() == {}


def test_hold_back_pushes_only_the_due_object_row(user, team):
    pickup_id = pickup_flow._next_id()
    pickup_flow._store(pickup_id, _req(user, team), NOW)
    assert pickup_flow._hold_back(pickup_id, NOW, NOW + pickups.RETRY) == 1
    row = pickup_flow._get(pickup_id)
    assert (row.next_attempt_at, row.reason, row.attempts) == (NOW + pickups.RETRY, "writes_disabled", 0)
    assert pickup_flow._hold_back(pickup_id, NOW, NOW + pickups.RETRY) == 0   # not due any more


def test_flipping_a_row_back_to_the_events_records_its_due_event(user, team):
    pickup_id = pickup_flow._next_id()
    pickup_flow._store(pickup_id, _req(user, team), NOW)
    ScheduledPickup.update(timed_by="events").where(ScheduledPickup.id == pickup_id).execute()
    assert _pickup_due() == {pickup_id: NOW - timedelta(minutes=1)}
    ScheduledPickup.update(timed_by="restate").where(ScheduledPickup.id == pickup_id).execute()
    assert _pickup_due() == {}                                                # and back: the event is dropped


def test_0077_rollback_and_forward(user, team):
    pickup_id = pickup_flow._next_id()
    pickup_flow._store(pickup_id, _req(user, team), NOW)
    db.execute_sql(ROLLBACK)
    cols = {r[0] for r in db.execute_sql(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'usr' AND table_name = 'scheduled_pickups'")}
    assert "timed_by" not in cols
    assert _pickup_due() == {pickup_id: NOW - timedelta(minutes=1)}           # back on the bus, at its time
    db.execute_sql(FORWARD)
    row = ScheduledPickup.get_by_id(pickup_id)
    assert pickup_flow._get(pickup_id) is None                                # an event-timed row now
    assert row.timed_by == "events" and _pickup_due() == {pickup_id: NOW - timedelta(minutes=1)}
