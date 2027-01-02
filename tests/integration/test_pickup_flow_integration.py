"""
Integration: the Pickup object's step functions against the real schema.

The write step is an upsert by the id the backend took from the sequence, so a rerun returns the row
it stored. What it refuses it keeps as a failed row. A command whose process died is settled under that id, so
the write and the settle can't both win. An attempt claims the row by its id.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from db.models.scheduled_pickups import ScheduledPickup
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import SchedulePickup
from services.steps import pickup_flow
from services.moves import scheduled_pickup_service as pickups

pytestmark = [pytest.mark.integration]

NOW = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 22)
WEMBY, HOLDER = 5104157, 4594268


@pytest.fixture
def user(integration_db):
    return User.create(email="flows@courtvision.dev", clerk_user_id="user_flows", created_at=datetime.utcnow())


@pytest.fixture
def team(user):
    info = {"provider": "espn", "league_id": 552315826, "team_name": "Minomjep", "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier="552315826Minomjep", league_info=json.dumps(info))


def _req(user, team, **kw):
    fields = dict(user_id=user.user_id, team_id=team.team_id, add_player_id=WEMBY, drop_player_id=HOLDER,
                  add_name="Victor Wembanyama", add_team="SA", drop_name="Anthony Edwards", drop_team="MIN",
                  scoring_period_id=62, nba_date=DAY, not_before_at=NOW - timedelta(minutes=1),
                  deadline_at=NOW + timedelta(days=1))
    fields.update(kw)
    return SchedulePickup(**fields)


def test_a_stored_row_is_claimed_by_its_attempt(user, team):
    pickup_id = pickup_flow._next_id()
    row = pickup_flow._store(pickup_id, _req(user, team, start_over_idle=True), NOW)
    assert (row.id, row.status) == (pickup_id, "pending")
    claimed = pickups._claim_due(NOW, pickup_id)
    assert claimed.id == pickup_id and claimed.attempts == 1 and claimed.reason == pickups.IN_PROGRESS
    assert claimed.start_over_idle is True                                    # as its owner left the desk's box
    assert pickup_flow.due_at(claimed) == NOW + pickups.LEASE


def test_the_write_step_is_an_upsert_by_id_and_keeps_a_second_pending_pickup_as_failed(user, team):
    pickup_id = pickup_flow._next_id()
    first = pickup_flow._store(pickup_id, _req(user, team), NOW)
    again = pickup_flow._store(pickup_id, _req(user, team, add_name="changed"), NOW + timedelta(seconds=5))
    assert again.id == first.id and again.add_name == "Victor Wembanyama"     # a rerun returns what it stored
    assert ScheduledPickup.select().where(ScheduledPickup.add_player_id == WEMBY).count() == 1
    assert pickup_flow._asked(team.team_id, WEMBY) == (1, True)
    second = pickup_flow._next_id()
    refused = pickup_flow._store(second, _req(user, team), NOW)               # one pending row per team and player
    assert (refused.id, refused.status, refused.reason, refused.detail) == (
        second, "failed", "duplicate", "he was already scheduled")
    assert pickup_flow._store(second, _req(user, team), NOW).status == "failed"           # and a rerun says so again
    pickups._cancel_pickup(team.team_id, pickup_id, NOW)
    assert pickup_flow._asked(team.team_id, WEMBY) == (2, False)              # so he can be scheduled under a key of its own
    nxt = pickup_flow._next_id()
    assert nxt > pickup_id
    plain = ScheduledPickup.create(user=user.user_id, team=team.team_id, add_player_id=6450, add_name="Kawhi Leonard",
                                   scoring_period_id=62, nba_date=DAY, not_before_at=NOW, created_at=NOW,
                                   updated_at=NOW)
    assert plain.id > nxt                                                     # the sequence is shared


def test_the_step_answers_and_tells_what_it_refused(user, team, monkeypatch):
    told = []

    async def pickup_result(result):
        told.append((result.pickup_id, result.outcome, result.reason))
    monkeypatch.setattr(pickup_flow.flow_emails, "pickup_result", pickup_result)
    first, second = pickup_flow._next_id(), pickup_flow._next_id()
    assert asyncio.run(pickup_flow.write(first, _req(user, team))).outcome == "stored"
    got = asyncio.run(pickup_flow.write(second, _req(user, team)))
    assert (got.outcome, got.due_at, got.pickup["status"]) == ("duplicate", None, "failed")
    assert told == [(second, "failed", "he was already scheduled")]
    gone = _req(user, team, team_id=team.team_id + 1000)
    got = asyncio.run(pickup_flow.write(pickup_flow._next_id(), gone))
    assert (got.outcome, got.error.error_code) == ("refused", "TEAM_NOT_FOUND")


def test_a_lost_answer_keeps_a_write_that_got_in(user, team):
    pickup_id = pickup_flow._next_id()
    stored = pickup_flow._store(pickup_id, _req(user, team), NOW)
    settled = pickup_flow._settle(pickup_id, _req(user, team), NOW + timedelta(seconds=15))
    assert (settled.id, settled.status, settled.reason) == (stored.id, "pending", None)
    assert ScheduledPickup.select().where(ScheduledPickup.id == pickup_id).count() == 1


def test_a_lost_answer_before_the_write_leaves_a_cancelled_row_the_write_keeps(user, team):
    pickup_id = pickup_flow._next_id()
    settled = pickup_flow._settle(pickup_id, _req(user, team), NOW)
    assert (settled.status, settled.reason) == ("cancelled", "flows_unavailable")
    late = pickup_flow._store(pickup_id, _req(user, team), NOW + timedelta(seconds=30))   # Restate's write, late
    assert (late.id, late.status) == (pickup_id, "cancelled") and pickup_flow._same(late, _req(user, team))
    assert pickup_flow.due_at(late) is None                                               # nothing to time
    again = pickup_flow._store(pickup_flow._next_id(), _req(user, team), NOW)             # the player is free to pick up
    assert again.status == "pending"


def test_the_write_takes_only_ids_handed_out_and_no_lane_holder(user, team):
    """`write` takes only an id the sequence handed out; a drop of a player an active stream lane holds
    is refused at the write, as at the desk."""
    from db.models.stream_lanes import StreamLane

    handed = pickup_flow._next_id()
    assert pickup_flow._handed_out(handed) and not pickup_flow._handed_out(handed + 1000)
    stored = pickup_flow._store(handed, _req(user, team), NOW)
    assert pickup_flow._get(handed).id == stored.id

    StreamLane.create(user=user.user_id, team=team.team_id, holder_player_id=HOLDER, holder_name="Anthony Edwards",
                      original_player_id=HOLDER, original_name="Anthony Edwards", start_period=62, end_period=68,
                      end_date=DAY + timedelta(days=6), next_period=62)
    refused = pickup_flow._store(pickup_flow._next_id(), _req(user, team, add_player_id=6450 + 1), NOW)
    assert (refused.status, refused.reason) == ("failed", "drop_is_lane_holder")
    assert pickup_flow._store(handed, _req(user, team), NOW).id == handed      # a rerun of a stored write still answers


def test_a_cancel(user, team):
    pickup_id = pickup_flow._next_id()
    pickup_flow._store(pickup_id, _req(user, team), NOW)
    assert pickups._cancel_pickup(team.team_id + 1000, pickup_id, NOW) is None
    prior, row = pickups._cancel_pickup(team.team_id, pickup_id, NOW)
    assert (prior, row.status) == ("pending", "cancelled")


def test_hold_back_pushes_only_a_due_row(user, team):
    pickup_id = pickup_flow._next_id()
    pickup_flow._store(pickup_id, _req(user, team), NOW)
    assert pickup_flow._hold_back(pickup_id, NOW, NOW + pickups.RETRY) == 1
    row = pickup_flow._get(pickup_id)
    assert (row.next_attempt_at, row.reason, row.attempts) == (NOW + pickups.RETRY, "writes_disabled", 0)
    assert pickup_flow._hold_back(pickup_id, NOW, NOW + pickups.RETRY) == 0   # not due any more
