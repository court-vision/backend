"""
A scheduled pickup's waiver claim: the rules (services/moves/pickup_claims.py), the attempt that puts one in, the ones that
ask how it ended, and the cancel that takes it back (services/moves/scheduled_pickup_service.py). ESPN, the writer and the
database are the scheduled pickup tests' stand-ins.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from cv_core.errors import ProviderAuthError
from schemas.scheduled_pickup import SchedulePickupReq
from services.clients.fantasy_writer_client import FantasyWriterRejected, FantasyWriterUnavailable, WriterResult
from services.dime import rosters
from services.leagues.espn_claims import Claims, EndedClaim, PendingClaim
from services.moves import pickup_claims, roster_protection
from services.moves import scheduled_pickup_service as svc
from services.moves.roster_transaction_service import RosterTransactionInvalid
from tests.unit import test_scheduled_pickup_service as pickups
from tests.unit.test_scheduled_pickup_service import (
    BE, CLAIM, DAY_D, DEADLINE, EDWARDS, JOKIC, KAWHI, NOW, PG, ROLLOVER, TODAY, UT,
    arrange_day_before, arrange_day_of, execute, limits, player, row, run, state, with_limits)

h, scheduling = pickups.h, pickups.scheduling

RUN_AT = ROLLOVER                                       # ESPN's processDate: the day's own 3 AM
LOOK = ROLLOVER - pickup_claims.FIRST_LOOK
AFTER = ROLLOVER + timedelta(minutes=45)                # the morning after, once ESPN has run the claims
IN = Claims(pending=(PendingClaim(CLAIM, KAWHI, EDWARDS, RUN_AT),))
NOTHING = Claims()


def ended(status, *, drop=EDWARDS, claim=CLAIM):
    return Claims(ended=(EndedClaim(claim, status, KAWHI, drop),))


def asked(**kw):
    """A pickup whose owner lets it claim."""
    return row(**{"claim_on_waivers": True, **kw})


def followed(**kw):
    """One whose claim is in."""
    return asked(**{"audit_id": 7, "claim_id": CLAIM, "attempts": 2, **kw})


def waiver_entry(until):
    return pickups.PoolEntry(KAWHI, "WAIVERS", 0, False, "Kawhi Leonard", "LAC", until)


def on_waivers(h, until=DAY_D):
    arrange_day_before(h)
    with_limits(h, limits())
    h.pool = {KAWHI: waiver_entry(until)}
    h.claims = [IN]


def morning(h, players):
    """ESPN's day has turned into the pickup's, with these on the roster."""
    h.boards = {None: state(players, period=3, current=3, nba_date="2026-10-22")}
    h.after_lineup = {None: state([player(JOKIC, "Nikola Jokic", UT), player(KAWHI, "Kawhi Leonard", PG, team="LAC")],
                                  period=3, current=3, nba_date="2026-10-22", version="v3")}
    h.claims_sent = {7: (KAWHI, EDWARDS)}


def jokic():
    return player(JOKIC, "Nikola Jokic", UT, game=True)


def edwards():
    return player(EDWARDS, "Anthony Edwards", BE, team="MIN")


def kawhi(slot=BE):
    return player(KAWHI, "Kawhi Leonard", slot, team="LAC")


# ---- the claim goes in ---------------------------------------------------------------


@pytest.mark.unit
def test_he_is_claimed_the_evening_before_when_his_owner_let_it(h):
    on_waivers(h)
    r = execute(h, asked())
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "claim_in", LOOK)
    (kind, sent), = h.claim_calls
    assert kind == "claim" and (sent["add_player_id"], sent["drop_player_id"], sent["scoring_period_id"]) == (KAWHI, EDWARDS, 2)
    assert h.txn_calls == [] and h.lineup_calls == []
    # Marked before it left, and then the row has the claim's id beside the write's
    assert [m[2] for m in h.marked] == [1] and h.deferred_audit_ids == [1] and h.claim_ids == [CLAIM]
    (audit,) = h.audits
    assert (audit["kind"], audit["source"]) == ("claim", "scheduled")
    assert audit["moves"] == [{"player_id": KAWHI, "action": "add", "name": "Kawhi Leonard"},
                              {"player_id": EDWARDS, "action": "drop", "name": "Anthony Edwards"}]
    assert h.updates == [(1, "applied", 200, None)] and h.settled == []


@pytest.mark.unit
def test_without_his_owners_word_he_is_waited_for(h):
    on_waivers(h)
    r = execute(h, row())
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "add_on_waivers", NOW + svc.WAIVER_RETRY)
    assert h.claim_calls == [] and h.audits == []


@pytest.mark.unit
@pytest.mark.parametrize("until", [DAY_D + timedelta(days=1), TODAY, None])
def test_a_claim_that_couldnt_be_won_for_the_day_isnt_put_in(h, until):
    on_waivers(h, until)
    r = execute(h, asked())
    assert (r.reason, h.claim_calls) == ("add_on_waivers", [])


@pytest.mark.unit
def test_on_the_day_itself_its_too_late_to_claim(h):
    """ESPN runs the claims as the day begins, and hasn't come to his yet: he clears, or goes, within hours."""
    arrange_day_of(h)
    h.pool = {KAWHI: waiver_entry(DAY_D)}
    r = execute(h, asked(), now=AFTER)
    assert (r.reason, h.claim_calls) == ("add_on_waivers", [])


@pytest.mark.unit
def test_a_free_agent_is_simply_added(h):
    arrange_day_before(h)
    assert execute(h, asked()).outcome == "executed" and h.claim_calls == [] and len(h.txn_calls) == 1


@pytest.mark.unit
@pytest.mark.parametrize("acquisitions", [limits(bids=True), None])
def test_a_league_that_bids_or_may_is_never_sent_a_claim(h, acquisitions):
    on_waivers(h)
    with_limits(h, acquisitions)
    assert (execute(h, asked()).reason, h.claim_calls) == ("add_on_waivers", [])


@pytest.mark.unit
@pytest.mark.parametrize("claims", [True, False])
def test_his_owners_word_goes_with_the_pickup(scheduling, claims):
    scheduling.pool = {KAWHI: waiver_entry(DAY_D)}
    pickups.schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3, claim_on_waivers=claims))
    assert [w.claim_on_waivers for w in scheduling.flow_writes] == [claims]


@pytest.mark.unit
def test_a_league_that_bids_is_told_so_when_a_claim_is_scheduled(scheduling):
    with_limits(scheduling, limits(bids=True))
    with pytest.raises(svc.ScheduledPickupInvalid) as no:
        pickups.schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3, claim_on_waivers=True))
    assert no.value.data["reason"] == "league_bids" and "once he clears" in no.value.message
    assert scheduling.flow_writes == []
    pickups.schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))       # without one it is as ever
    assert len(scheduling.flow_writes) == 1


@pytest.mark.unit
def test_the_claim_waits_for_the_first_tip_as_the_add_does(h):
    on_waivers(h)
    r = execute(h, asked(), now=NOW - timedelta(hours=2))
    assert (r.reason, h.claim_calls) == ("before_first_tip", [])


@pytest.mark.unit
def test_a_claim_whose_drop_is_gone_goes_in_alone_into_an_open_spot(h):
    on_waivers(h)
    h.boards[None] = state([jokic()], acq=limits())
    h.claims = [Claims(pending=(PendingClaim(CLAIM, KAWHI, None, RUN_AT),))]
    r = execute(h, asked())
    assert (r.reason, h.claim_calls[0][1]["drop_player_id"], h.claim_ids) == ("claim_in", None, [CLAIM])


@pytest.mark.unit
def test_a_claim_espn_took_and_doesnt_list_goes_by_the_id_it_answered_with(h):
    on_waivers(h)
    h.claims = [NOTHING]
    r = execute(h, asked())
    assert (r.reason, r.next_attempt_at, h.claim_ids) == ("claim_in", LOOK, [CLAIM])
    assert h.updates == [(1, "applied_unverified", 200, None)]


@pytest.mark.unit
def test_a_claim_without_an_id_is_looked_for_soon(h):
    on_waivers(h)
    h.claim, h.claims = [WriterResult(True, 200, 200, "{}")], [NOTHING]
    r = execute(h, asked())
    assert (r.reason, r.next_attempt_at, h.claim_ids) == ("claim_in", NOW + svc.RETRY, [None])


@pytest.mark.unit
def test_the_same_claim_in_already_is_this_pickups(h):
    """Put in on ESPN, or by an attempt whose answer was lost."""
    on_waivers(h)
    h.claim = [FantasyWriterRejected("A pending transaction of this type already exists.", espn_status=409,
                                     espn_error_code="TRAN_DUPLICATE_PENDING_TRANSACTION")]
    r = execute(h, asked())
    assert (r.outcome, r.reason, h.claim_ids, h.deferred_audit_ids) == ("deferred", "claim_in", [CLAIM], [1])
    assert h.updates[0][1] == "rejected" and h.claims_taken == [1]      # refused, and in all the same


@pytest.mark.unit
def test_a_claim_espn_refuses_leaves_him_to_be_waited_for(h):
    on_waivers(h)
    h.claim = [FantasyWriterRejected("No.", espn_status=409, espn_error_code="TRAN_SOMETHING")]
    r = execute(h, asked())
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "espn_rejected", ROLLOVER)
    assert h.deferred_audit_ids == [None] and h.claim_ids == [None]


@pytest.mark.unit
def test_a_protected_drop_is_never_claimed_for(h, monkeypatch):
    on_waivers(h)

    async def guard(team_id, drop, name=None):
        raise RosterTransactionInvalid(message="No", data={"reason": roster_protection.DROP_PROTECTED})
    monkeypatch.setattr(roster_protection, "guard", guard)
    r = execute(h, asked())
    assert (r.outcome, r.reason, h.claim_calls) == ("skipped", "drop_protected", [])


# ---- the answer to it is lost --------------------------------------------------------


@pytest.mark.unit
def test_a_claim_with_no_answer_that_espn_lists_is_in(h):
    on_waivers(h)
    h.claim = [FantasyWriterUnavailable("down")]
    r = execute(h, asked())
    assert (r.reason, h.claim_ids, h.updates[0][1]) == ("claim_in", [CLAIM], "applied")


@pytest.mark.unit
def test_a_claim_nobody_could_ask_about_is_asked_about_and_put_in_again_when_it_isnt_there(h, monkeypatch):
    on_waivers(h)
    h.claim, h.claims = [FantasyWriterUnavailable("down")], [RuntimeError("ESPN is down")]
    r = execute(h, asked())
    assert (r.reason, h.deferred_audit_ids, h.claim_ids) == ("writer_unavailable", [1], [None])

    h.claims = [NOTHING, IN]                            # the look, and the read after the second send
    r = execute(h, asked(audit_id=1, attempts=2))
    assert (r.reason, h.claim_ids[-1], len(h.claim_calls)) == ("claim_in", CLAIM, 2)
    assert h.unmarked == [1] and h.claims_over == [(1, "claim_unseen")]


@pytest.mark.unit
def test_a_claim_with_no_answer_that_is_in_after_all_isnt_sent_again(h):
    on_waivers(h)
    h.claims_sent = {7: (KAWHI, EDWARDS)}
    r = execute(h, asked(audit_id=7, attempts=2))
    assert (r.reason, h.claim_ids, h.claim_calls, h.pool_calls) == ("claim_in", [CLAIM], [], [])


@pytest.mark.unit
def test_a_claim_with_no_answer_that_espn_ran_is_known_by_its_players(h):
    morning(h, [jokic(), kawhi()])
    h.claims = [ended("EXECUTED")]
    assert execute(h, asked(audit_id=7, attempts=2), now=AFTER).reason == "claim_won"
    assert h.settled[0][1]["claim_id"] == CLAIM


# ---- how it ended --------------------------------------------------------------------


@pytest.mark.unit
def test_a_won_claim_is_the_pickup_made_and_he_is_seated(h, monkeypatch):
    followed_by_dime = []

    async def moved(*who):
        followed_by_dime.append(who)
    monkeypatch.setattr(rosters, "moved", moved)
    morning(h, [jokic(), kawhi()])
    h.claims = [ended("EXECUTED")]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason, r.verified, r.seated_slot, r.audit_id) == ("executed", "claim_won", True, "PG", 7)
    assert h.claim_reads == [(1, 3)] and h.claim_calls == [] and h.txn_calls == []
    (_, fields), = h.settled
    assert (fields["status"], fields["audit_id"], fields["claim_id"]) == ("executed", 7, CLAIM)
    assert h.claims_over == [] and followed_by_dime == [(21, KAWHI, EDWARDS)]


@pytest.mark.unit
def test_he_on_the_roster_is_enough_when_espn_hasnt_listed_the_end(h):
    morning(h, [jokic(), kawhi(PG)])
    h.claims = [NOTHING]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason, r.seated_slot, h.lineup_calls) == ("executed", "claim_won", "PG", [])


@pytest.mark.unit
@pytest.mark.parametrize("players, reason", [([jokic(), kawhi(PG)], "drop_missing"),
                                             ([jokic(), kawhi(PG), edwards()], "drop_protected")])
def test_a_claim_won_without_its_drop_says_why_nobody_was_dropped(h, players, reason):
    morning(h, players)
    h.claims_sent, h.claims = {7: (KAWHI, None)}, [ended("EXECUTED", drop=None)]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason, r.verified) == ("executed", reason, True)


@pytest.mark.unit
@pytest.mark.parametrize("status, outcome, reason", [
    ("FAILED_INVALIDPLAYERSOURCE", "skipped", "claim_lost"),
    ("FAILED_ROSTERLIMIT", "skipped", "roster_full"),
    ("FAILED_MATCHUPACQUISITIONLIMIT", "skipped", "acquisition_limit"),
    ("FAILED_PLAYERNOTONROSTER", "skipped", "drop_missing"),
    ("CANCELED", "skipped", "claim_canceled"),
    ("FAILED_NEWRULE", "failed", "claim_failed"),
])
def test_a_claim_that_came_to_nothing_ends_the_pickup_with_espns_reason(h, status, outcome, reason):
    morning(h, [jokic(), edwards()])
    h.claims = [ended(status)]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason) == (outcome, reason)
    assert h.claims_over == [(7, "NEWRULE" if reason == "claim_failed" else reason)]
    assert r.detail == ("ESPN ran the claim and said NEWRULE" if reason == "claim_failed" else None)
    assert h.txn_calls == h.claim_calls == []


@pytest.mark.unit
def test_a_failed_claim_on_somebody_who_came_by_another_way(h):
    morning(h, [jokic(), kawhi()])
    h.claims = [ended("FAILED_INVALIDPLAYERSOURCE")]
    assert execute(h, followed(), now=AFTER).reason == "already_on_roster"


@pytest.mark.unit
def test_a_claim_still_waiting_is_looked_at_again_past_the_deadline_too(h):
    """ESPN is late. What it makes of the claim doesn't change with the day's first tip."""
    morning(h, [jokic(), edwards()])
    h.claims = [IN]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "claim_in", AFTER + pickup_claims.LOOK_AGAIN)
    late = DEADLINE + timedelta(minutes=5)
    r = execute(h, followed(attempts=9), now=late)
    assert (r.outcome, r.next_attempt_at) == ("deferred", late + pickup_claims.LOOK_AGAIN)


@pytest.mark.unit
def test_a_claim_taken_back_on_espns_site_the_evening_before_ends_the_pickup(h):
    """ESPN files it under the day it was taken back on, and has nothing of it under the pickup's own."""
    arrange_day_of(h)
    h.claims_sent, h.claims = {7: (KAWHI, EDWARDS)}, [NOTHING, ended("CANCELED")]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason, h.claim_reads) == ("skipped", "claim_canceled", [(1, 3), (1, 2)])
    assert h.txn_calls == [] and h.claims_over == [(7, "claim_canceled")]


@pytest.mark.unit
def test_a_claim_that_was_in_and_is_gone_without_a_word_is_never_made_an_add(h):
    """He is a free agent by now, and his owner may have let him be one."""
    arrange_day_of(h)
    h.claims_sent, h.claims = {7: (KAWHI, EDWARDS)}, [NOTHING]
    r = execute(h, followed(), now=AFTER)
    assert (r.outcome, r.reason, h.claim_ids) == ("deferred", "claim_unseen", [CLAIM])
    assert r.next_attempt_at == AFTER + pickup_claims.LOOK_AGAIN
    r = execute(h, followed(attempts=9, put_off_for="claim_unseen"), now=ROLLOVER + pickup_claims.RUN_BY)
    assert (r.outcome, r.reason, r.detail) == ("failed", "claim_unseen", None)
    assert h.txn_calls == h.claim_calls == [] and h.claims_over == [(7, "claim_unseen")]


@pytest.mark.unit
def test_a_claim_that_espn_never_had_leaves_the_pickup_to_go_on(h):
    arrange_day_of(h)
    h.claims_sent, h.claims = {7: (KAWHI, EDWARDS)}, [NOTHING]
    r = execute(h, asked(audit_id=7, attempts=3), now=AFTER)
    assert (r.outcome, r.reason) == ("executed", None) and len(h.txn_calls) == 1
    assert h.unmarked == [1] and h.claims_over == [(7, "claim_unseen")]


@pytest.mark.unit
def test_a_row_cancelled_under_the_look_sends_nothing(h):
    arrange_day_of(h)
    h.claims_sent, h.claims, h.held = {7: (KAWHI, EDWARDS)}, [NOTHING], False
    assert execute(h, asked(audit_id=7, attempts=2), now=AFTER) is None and h.txn_calls == []


@pytest.mark.unit
def test_espn_out_of_reach_keeps_the_claim_on_the_row(h):
    morning(h, [jokic(), edwards()])
    h.claims = [RuntimeError("down")]
    r = execute(h, followed(), now=AFTER)
    assert (r.reason, h.claim_ids, h.deferred_audit_ids) == ("provider_error", [CLAIM], [7])


@pytest.mark.unit
@pytest.mark.parametrize("fails, reason", [(None, "claim_in"), (RuntimeError("down"), "provider_error"),
                                           (ProviderAuthError("espn", "Sign in again"), "auth_expired")])
def test_a_pickup_out_of_attempts_goes_on_looking_while_its_claim_may_be_in(h, fails, reason):
    """Ended, it couldn't be called off any more, and ESPN would still bring the one and drop the other."""
    morning(h, [jokic(), edwards()])
    h.claims = [IN]
    if fails:
        h.boards[None] = fails
    worn = followed(attempts=svc.MAX_ATTEMPTS + 5, next_attempt_at=None)
    r = execute(h, worn, now=AFTER)
    assert (r.outcome, r.reason, h.settled, h.claim_ids) == ("deferred", reason, [], [CLAIM])
    # A day after the run nothing else keeps it, only ESPN's own word that the claim waits
    late = execute(h, followed(attempts=svc.MAX_ATTEMPTS + 5, next_attempt_at=None), now=ROLLOVER + pickup_claims.GIVE_UP)
    assert late.outcome == ("failed" if fails else "deferred")


@pytest.mark.unit
def test_an_unknown_reason_is_told_to_james_and_a_lost_claim_isnt(h, monkeypatch):
    said = []
    monkeypatch.setattr(svc, "SETTLED", SimpleNamespace(
        ok=lambda **kw: said.append("ok"), failed=lambda why, **kw: said.append(why), refused=lambda why, **kw: said.append("no")))
    morning(h, [jokic(), edwards()])
    for claims in (ended("FAILED_INVALIDPLAYERSOURCE"), ended("FAILED_NEWRULE"), NOTHING):
        h.claims = [claims]
        execute(h, followed(), now=ROLLOVER + pickup_claims.RUN_BY)
    assert said == ["no", "claim_failed: NEWRULE", "claim_unseen"]


# ---- the player it drops is protected while it waits ---------------------------------


@pytest.fixture
def protected(h, monkeypatch):
    """The claim is in, and its drop was protected after: taking it back failed then."""
    on_waivers(h)
    h.claims_sent = {7: (KAWHI, EDWARDS)}

    async def ids(team_id):
        return frozenset({EDWARDS})
    monkeypatch.setattr(roster_protection, "ids", ids)
    return h


@pytest.mark.unit
def test_the_look_before_the_run_takes_the_claim_back(protected):
    full = [jokic(), edwards(), player(1, "A", BE), player(2, "B", BE)]
    protected.boards[None] = state(full, acq=limits())
    r = execute(protected, followed(), now=LOOK)
    assert [kind for kind, _ in protected.claim_calls] == ["cancel"]
    assert (r.outcome, r.reason) == ("skipped", "drop_protected")
    assert protected.claims_over == [(7, "taken_back")] and protected.unmarked == [1]


@pytest.mark.unit
def test_with_an_open_spot_he_is_claimed_again_and_nobody_goes(protected):
    """As a pickup whose drop was protected before its claim went in."""
    alone = Claims(pending=(PendingClaim("another", KAWHI, None, RUN_AT),))
    protected.claims = [IN, NOTHING, alone]                 # the look, the read after the cancel, the one after the claim
    protected.claim = [WriterResult(True, 200, 200, "{}"), WriterResult(True, 200, 200, "{}", claim_id="another")]
    r = execute(protected, followed(), now=LOOK)
    assert [(kind, sent.get("drop_player_id")) for kind, sent in protected.claim_calls] == [("cancel", None), ("claim", None)]
    assert (r.outcome, r.reason, r.next_attempt_at, protected.claim_ids) == (
        "deferred", "claim_in", LOOK + pickup_claims.LOOK_AGAIN, ["another"])


@pytest.mark.unit
def test_a_claim_that_cant_be_taken_back_is_tried_again_until_the_run(protected):
    protected.claim = [FantasyWriterUnavailable("down")]
    r = execute(protected, followed(), now=LOOK)
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "claim_in", LOOK + svc.RETRY)
    assert protected.claim_ids == [CLAIM] and protected.deferred_audit_ids == [7]
    assert protected.claims_over == protected.unmarked == protected.settled == []


@pytest.mark.unit
def test_protections_nobody_could_read_are_asked_for_again_soon(protected, monkeypatch):
    async def down(team_id):
        raise RuntimeError("the database is down")
    monkeypatch.setattr(roster_protection, "ids", down)
    r = execute(protected, followed(), now=LOOK)
    assert (r.reason, r.next_attempt_at) == ("protections_unread", LOOK + svc.RETRY)
    assert protected.claim_ids == [CLAIM] and protected.claim_calls == []


# ---- the cancel ----------------------------------------------------------------------


def take_back(h, r=None):
    return run(svc.ScheduledPickupService.take_back(r or followed(), NOW, "claim_in", LOOK))


@pytest.fixture
def held(h):
    """Its claim is in, and a cancel holds the row."""
    arrange_day_before(h)
    h.claims_sent = {7: (KAWHI, EDWARDS)}
    h.claims = [NOTHING]
    return h


@pytest.mark.unit
def test_a_cancel_takes_the_claim_back_first(held):
    assert take_back(held) == "cancelled"
    (kind, sent), = held.claim_calls
    assert kind == "cancel" and sent["claim_id"] == CLAIM and sent["espn_team_id"] == 1
    assert [(a["kind"], a["source"]) for a in held.audits] == [("claim_cancel", "scheduled")]
    assert held.claims_over == [(7, "taken_back")]
    (_, fields), = held.settled
    assert (fields["status"], fields["audit_id"], fields["claim_id"]) == ("cancelled", 7, CLAIM) and held.deferred == []


NOT_FOUND = FantasyWriterRejected("Transaction with ID … could not be found.", espn_status=409, espn_error_code="TRAN_NOT_FOUND")


@pytest.mark.unit
@pytest.mark.parametrize("claims, on_roster, outcome", [
    (ended("FAILED_INVALIDPLAYERSOURCE"), False, "cancelled"),
    (ended("CANCELED"), False, "cancelled"),            # by hand on ESPN, or by the cancel beside this one
    (NOTHING, False, "claim_kept"),                    # ESPN is running the claims: he may still come
    (ended("EXECUTED"), True, "in_progress"),           # he is on the team: the next attempt says so
    (NOTHING, True, "in_progress"),
    (IN, False, "claim_kept"),
])
def test_a_claim_that_isnt_waiting_any_more_is_asked_about(held, claims, on_roster, outcome):
    held.claim, held.claims = [NOT_FOUND], [claims]
    if on_roster:
        held.boards[None] = state([jokic(), kawhi()])
    assert take_back(held) == outcome
    if outcome == "cancelled":
        assert held.settled[0][1]["status"] == "cancelled"
    else:
        # The row is as it was: still pending, its claim on it, and looked at when it would have been
        assert held.settled == [] and held.deferred == [(1, LOOK, "claim_in", None)]
        assert held.claim_ids == [CLAIM] and held.deferred_audit_ids == [7] and held.claims_over == []


@pytest.mark.unit
def test_a_cancel_after_the_run_finds_that_it_was_taken_back_the_evening_before(held):
    morning(held, [jokic(), edwards()])
    held.claim, held.claims = [NOT_FOUND], [NOTHING, ended("CANCELED")]
    assert take_back(held) == "cancelled" and held.claim_reads == [(1, 3), (1, 2)]


@pytest.mark.unit
@pytest.mark.parametrize("breaks", ["writer", "board", "sign_in", "writes_off"])
def test_a_claim_that_couldnt_be_taken_back_is_never_said_to_be(held, monkeypatch, breaks):
    if breaks == "writer":
        held.claim, held.claims = [FantasyWriterUnavailable("down")], [IN]
    elif breaks == "board":
        held.boards[None] = RuntimeError("down")
    elif breaks == "sign_in":
        held.boards[None] = ProviderAuthError("espn", "Sign in again")
    else:
        monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    assert take_back(held) == "claim_kept"
    assert held.settled == [] and held.deferred == [(1, LOOK, "claim_in", None)] and held.claim_ids == [CLAIM]


@pytest.mark.unit
def test_a_cancel_with_no_answer_that_espn_shows_was_made(held, monkeypatch):
    monkeypatch.setattr("services.leagues.write_readback.READBACK_DELAYS_S", (0.0,))
    held.claim, held.claims = [FantasyWriterUnavailable("down")], [IN, ended("CANCELED")]
    assert take_back(held) == "cancelled"


@pytest.mark.unit
@pytest.mark.parametrize("claims", [NOTHING, ended("EXECUTED"), ended("FAILED_INVALIDPLAYERSOURCE")])
def test_a_claim_that_left_the_list_while_no_answer_came_may_have_been_run(held, monkeypatch, claims):
    """ESPN takes a claim off the list when it runs it too: the pickup stays, and its next look says how it ended."""
    monkeypatch.setattr("services.leagues.write_readback.READBACK_DELAYS_S", (0.0,))
    held.claim, held.claims = [FantasyWriterUnavailable("down")], [claims]
    assert take_back(held) == "claim_kept"
    assert held.settled == [] and held.claim_ids == [CLAIM] and held.claims_over == []


@pytest.mark.unit
def test_the_owner_is_told_that_the_claim_is_still_in(monkeypatch):
    from services.steps import pickup_flow

    async def cancel(team_id, pickup_id):
        return "claim_kept", svc.to_schema(followed(reason="claim_in"))
    monkeypatch.setattr(pickup_flow, "cancel", cancel)
    with pytest.raises(svc.ScheduledPickupClaimKept) as kept:
        run(svc.ScheduledPickupService.cancel(pickups.TEAM, 1))
    assert kept.value.status_code == 503 and "still in" in kept.value.message
    assert kept.value.data["pickup"]["reason"] == "claim_in"


# ---- the rules -----------------------------------------------------------------------


@pytest.mark.unit
def test_when_a_waiting_claim_is_looked_at():
    at = pickup_claims.next_look
    assert at(DAY_D, RUN_AT, NOW) == at(DAY_D, None, NOW) == LOOK < RUN_AT
    assert at(DAY_D, RUN_AT, LOOK) == LOOK + pickup_claims.LOOK_AGAIN
