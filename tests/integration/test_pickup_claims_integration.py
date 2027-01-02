"""
Integration: the waiver claim of a scheduled pickup against the real schema.

The unit layer decides what a claim's standing makes of the pickup; here the table decides who holds the row while the claim is
taken back, which write a claim's id goes with, and what migration 0136 lets in and leaves behind.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from peewee import IntegrityError

from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.nba_calendar import fantasy_day_start
from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.roster_moves import RosterMove
from db.models.scheduled_pickups import ScheduledPickup
from schemas.flows import SchedulePickup
from services.moves import pickup_claims
from services.moves import scheduled_pickup_service as svc
from services.moves.move_door import Claim, ClaimBack
from services.steps import pickup_flow

pytestmark = [pytest.mark.integration]

DAY = date(2027, 1, 3)
NOW = datetime(2027, 1, 2, 23, 5, tzinfo=timezone.utc)
RUN = datetime(2027, 1, 3, 8, 30, tzinfo=timezone.utc)
WEMBY, HOLDER = 5104157, 4594268


@pytest.fixture
def user(integration_db):
    return User.create(email="claims@courtvision.dev", clerk_user_id="user_claims", created_at=datetime.utcnow())


@pytest.fixture
def team(user):
    info = {"provider": "espn", "league_id": 552315826, "team_name": "Minomjep", "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier="552315826Minomjep", league_info=json.dumps(info))


def _pickup(user, team, **kw):
    fields = dict(user=user.user_id, team=team.team_id, add_player_id=WEMBY, drop_player_id=HOLDER,
                  add_name="Victor Wembanyama", add_team="SA", drop_name="Anthony Edwards", drop_team="MIN",
                  scoring_period_id=75, nba_date=DAY, not_before_at=NOW - timedelta(hours=1), deadline_at=NOW + timedelta(days=1),
                  created_at=NOW, updated_at=NOW, claim_on_waivers=True)
    return ScheduledPickup.create(**(fields | kw))


def _write(user, team, move, status="applied"):
    return RosterMove.create(user=user.user_id, team=team.team_id, nba_date=DAY, scoring_period_id=74, source="scheduled",
                             kind=move.kind, status=status, moves=move.logged())


def _claimed(user, team):
    """A pickup whose claim is in, as an attempt leaves it."""
    row = _pickup(user, team)
    held = svc._claim_due(NOW, row.id)
    sent = _write(user, team, Claim(WEMBY, HOLDER, {}))
    assert svc._mark_in_flight(row.id, held.attempts, sent.id, NOW, NOW + svc.LEASE)
    assert svc._defer_row(row.id, held.attempts, NOW, RUN, "claim_in", None, sent.id, claim_id="a-claim")
    return ScheduledPickup.get_by_id(row.id)


def test_a_claim_that_is_in_keeps_the_pickup_pending_with_its_id_and_its_write(user, team):
    row = _claimed(user, team)
    assert (row.status, row.reason, row.claim_id, row.next_attempt_at) == ("pending", "claim_in", "a-claim", RUN)
    assert svc._claim_sent(row.audit_id) == (WEMBY, HOLDER)
    looked = svc._claim_due(RUN, row.id)                                      # the look after ESPN's run keeps both
    assert (looked.claim_id, looked.audit_id) == ("a-claim", row.audit_id)
    assert svc._settle_row(row.id, looked.attempts, RUN, status="executed", reason="claim_won", audit_id=row.audit_id,
                           claim_id=looked.claim_id)
    assert ScheduledPickup.get_by_id(row.id).claim_id == "a-claim"


def test_only_a_claims_own_write_is_read_as_one_and_marked_as_over(user, team):
    claim, back = _write(user, team, Claim(WEMBY, None, {})), _write(user, team, ClaimBack("a-claim", WEMBY, None, {}))
    add = RosterMove.create(user=user.user_id, team=team.team_id, nba_date=DAY, scoring_period_id=74, source="scheduled",
                            kind="transaction", status="applied", moves=[{"player_id": WEMBY, "action": "add"}])
    assert [svc._claim_sent(w.id) for w in (claim, back, add)] == [(WEMBY, None), None, None]
    for write in (claim, back, add):
        svc._claim_over(write.id, "ROSTERLIMIT")
    assert [(w.status, w.error) for w in map(RosterMove.get_by_id, (claim.id, back.id, add.id))] == [
        ("rejected", "ROSTERLIMIT"), ("applied", None), ("applied", None)]


def test_a_claim_found_at_espn_is_ours_in_the_log_whatever_its_answer_was(user, team):
    lost, twice = (_write(user, team, Claim(WEMBY, HOLDER, {}), status) for status in ("failed", "rejected"))
    lineup = RosterMove.create(user=user.user_id, team=team.team_id, nba_date=DAY, scoring_period_id=74, source="scheduled",
                               kind="lineup", status="failed", error="no answer", moves=[])
    RosterMove.update(error="no answer").execute()
    for write in (lost, twice, lineup):
        svc._claim_taken(write.id)
    assert [(w.status, w.error) for w in map(RosterMove.get_by_id, (lost.id, twice.id, lineup.id))] == [
        ("applied", None), ("applied", None), ("failed", "no answer")]


def test_an_attempt_may_send_again_once_espn_shows_no_claim_of_its(user, team):
    row = _claimed(user, team)
    held = svc._claim_due(RUN, row.id)
    assert not svc._unmark(row.id, held.attempts - 1, RUN)                    # an attempt that lost its row
    assert svc._unmark(row.id, held.attempts, RUN)
    now = ScheduledPickup.get_by_id(row.id)
    assert (now.status, now.reason, now.audit_id, now.claim_id) == ("pending", "in_progress", None, None)


def test_a_cancel_holds_the_pickup_while_it_takes_the_claim_back(user, team):
    row = _claimed(user, team)
    other = Team.create(user_id=user.user_id, team_identifier="x", league_info="{}")
    assert pickup_flow._claim_is_in(team.team_id, row.id) and not pickup_flow._claim_is_in(other.team_id, row.id)
    assert svc._hold_claim(other.team_id, row.id, NOW) is None
    held, reason, when = svc._hold_claim(team.team_id, row.id, NOW)
    assert (held.reason, held.attempts, reason, when) == ("in_progress", row.attempts + 1, "claim_in", RUN)
    # a second cancel beside it, and an attempt, leave it alone
    assert svc._hold_claim(team.team_id, row.id, NOW) is None
    assert svc._cancel_pickup(team.team_id, row.id, NOW)[0] == "in_progress"
    assert svc._claim_due(NOW, row.id) is None
    # ESPN wouldn't: the pickup goes back to what it was
    assert svc._defer_row(row.id, held.attempts, NOW, when, reason, None, held.audit_id, held.claim_id)
    back = ScheduledPickup.get_by_id(row.id)
    assert (back.reason, back.next_attempt_at, back.claim_id, back.audit_id) == ("claim_in", RUN, "a-claim", row.audit_id)


def test_a_cancel_that_died_gives_the_pickup_up_when_its_lease_runs_out(user, team):
    row = _claimed(user, team)
    assert svc._hold_claim(team.team_id, row.id, NOW) is not None
    assert svc._hold_claim(team.team_id, row.id, NOW + svc.LEASE + timedelta(seconds=1)) is not None


def test_a_pickup_out_of_attempts_is_looked_at_again_while_its_claim_may_be_in(user, team):
    row = _claimed(user, team)
    ScheduledPickup.update(attempts=svc.MAX_ATTEMPTS + 3).execute()
    got = svc._claim_due(RUN, row.id)
    assert (got.status, got.attempts, got.claim_id) == ("pending", svc.MAX_ATTEMPTS + 4, "a-claim")
    # That look died, as did those after it. A day after ESPN's run the pickup ends
    late = fantasy_day_start(row.nba_date) + pickup_claims.GIVE_UP
    assert svc._claim_due(late - timedelta(minutes=1), row.id).status == "pending"
    assert svc._claim_due(late + svc.LEASE, row.id).status == "failed"


def test_a_pickup_without_a_claim_or_with_an_attempt_running_isnt_held(user, team):
    plain = _pickup(user, team)
    assert svc._hold_claim(team.team_id, plain.id, NOW) is None and not pickup_flow._claim_is_in(team.team_id, plain.id)
    ScheduledPickup.update(status="cancelled").execute()
    looking = _claimed(user, team)
    svc._claim_due(RUN, looking.id)
    assert svc._hold_claim(team.team_id, looking.id, RUN + timedelta(seconds=5)) is None


def test_the_cancel_step_answers_what_came_of_the_claim(user, team, monkeypatch):
    row = _claimed(user, team)
    outcomes = iter(["claim_kept", "cancelled"])
    asked = []

    async def take_back(held, now, reason, when):
        asked.append((held.id, reason, when))
        outcome = next(outcomes)
        if outcome == "cancelled":
            svc._settle_row(held.id, held.attempts, now, status="cancelled", audit_id=held.audit_id)
        else:
            svc._defer_row(held.id, held.attempts, now, when, reason, None, held.audit_id, held.claim_id)
        return outcome

    monkeypatch.setattr(svc.ScheduledPickupService, "take_back", staticmethod(take_back))
    first = asyncio.run(pickup_flow.cancel_step(row.id, team.team_id))
    assert (first.outcome, ScheduledPickup.get_by_id(row.id).status) == ("claim_kept", "pending")
    second = asyncio.run(pickup_flow.cancel_step(row.id, team.team_id))
    assert (second.outcome, ScheduledPickup.get_by_id(row.id).status) == ("cancelled", "cancelled")
    assert asked == [(row.id, "claim_in", RUN)] * 2


def test_the_owners_word_is_stored_and_is_no_unless_it_was_asked_for(user, team):
    fields = dict(user_id=user.user_id, team_id=team.team_id, add_player_id=WEMBY, drop_player_id=HOLDER,
                  add_name="Victor Wembanyama", add_team="SA", drop_name="Anthony Edwards", drop_team="MIN",
                  scoring_period_id=75, nba_date=DAY, not_before_at=NOW, deadline_at=NOW + timedelta(days=1))
    assert pickup_flow._store(pickup_flow._next_id(), SchedulePickup(**fields, claim_on_waivers=True), NOW).claim_on_waivers
    ScheduledPickup.delete().execute()
    assert pickup_flow._store(pickup_flow._next_id(), SchedulePickup(**fields), NOW).claim_on_waivers is False


def test_0136_and_its_rollback_keep_the_claims_in_the_log(user, team):
    forward = (Path(MIGRATIONS_DIR) / "0136__waiver_claims.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0136__waiver_claims.rollback.sql").read_text()
    row, claim = _pickup(user, team), _write(user, team, Claim(WEMBY, HOLDER, {}))
    try:
        for _ in range(2):                                                    # either file may run again
            db.execute_sql(rollback)
        assert RosterMove.get_by_id(claim.id).kind == "claim"
        with pytest.raises(IntegrityError), db.atomic():
            _write(user, team, Claim(WEMBY, None, {}))
    finally:
        for _ in range(2):
            with db.atomic():
                db.execute_sql(forward)
    assert ScheduledPickup.get_by_id(row.id).claim_on_waivers is False        # a pickup nobody was asked about
    assert _write(user, team, ClaimBack("a-claim", WEMBY, None, {})).kind == "claim_cancel"
    with pytest.raises(IntegrityError), db.atomic():
        RosterMove.create(user=user.user_id, team=team.team_id, nba_date=DAY, scoring_period_id=74, source="scheduled",
                          kind="bid", status="applied", moves=[])
