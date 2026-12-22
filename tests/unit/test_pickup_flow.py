"""
The Restate pilot's backend side (Backboard row `restate-flows`, step 1): the commands the desk's
routes send to the Pickup object (services/flows_client.py, services/pickup_flow.py) and the steps
the flows service calls back (api/v1/internal/flows.py). The database and Restate are faked here;
tests/integration/test_pickup_flow_integration.py runs the steps on a real Postgres.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from cv_core.catalog.messages import PICKUP_CANCEL, PICKUP_SCHEDULE, CancelPickup, PickupAnswer, SchedulePickup

from schemas.scheduled_pickup import PickupResult, ScheduledPickupPlayer
from services import flows_client, pickup_flow
from services import scheduled_pickup_service as svc

WEMBY = 5104157            # Victor Wembanyama's ESPN id
NOW = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 22)


def run(coro):
    return asyncio.run(coro)


def row(**kw):
    base = dict(id=9, team_id=21, user_id=11, add_player_id=WEMBY, drop_player_id=None, add_name="Victor Wembanyama",
                add_team="SA", drop_name=None, drop_team=None, scoring_period_id=62, nba_date=DAY,
                not_before_at=NOW + timedelta(hours=2), deadline_at=None, next_attempt_at=None, attempts=0,
                status="pending", reason=None, detail=None, audit_id=None, lineup_audit_id=None, seated_slot_id=None,
                created_at=NOW, updated_at=NOW, executed_at=None, timed_by="restate", made_by_autopilot=False)
    base.update(kw)
    return SimpleNamespace(**base)


def write_req(**kw):
    base = dict(user_id=11, team_id=21, add_player_id=WEMBY, add_name="Victor Wembanyama", add_team="SA",
                scoring_period_id=62, nba_date=DAY, not_before_at=NOW + timedelta(hours=2))
    base.update(kw)
    return SchedulePickup(**base)


def over_the_wire(got: PickupAnswer) -> PickupAnswer:
    """The answer as the command's caller reads it, after the step's response, the flow and Restate."""
    return PickupAnswer.model_validate_json(got.model_dump_json())


@pytest.fixture
def direct_db(monkeypatch):
    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(pickup_flow, "run_db", direct_run_db)


@pytest.fixture
def pilot(direct_db, monkeypatch):
    """The pilot switched on, and every id one the sequence handed out."""
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(pickup_flow, "_handed_out", lambda pickup_id: True)


# ---- flows_client ----------------------------------------------------------------------------


@pytest.fixture
def restate(monkeypatch):
    """Restate's ingress, answering from `answers` in turn (an exception is raised as a transport error)."""
    seen = SimpleNamespace(requests=[], answers=[])

    def handle(request: httpx.Request) -> httpx.Response:
        seen.requests.append(request)
        nxt = seen.answers.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        status, body = nxt
        return httpx.Response(status, json=body)

    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080/")
    monkeypatch.setattr(flows_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return seen


@pytest.mark.unit
def test_only_the_two_test_teams_are_in_the_pilot_and_only_with_restate_set(monkeypatch):
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", None)
    assert not flows_client.pickups_in_flows(21)
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    assert flows_client.pickups_in_flows(21) and flows_client.pickups_in_flows(24)
    assert not any(flows_client.pickups_in_flows(t) for t in (23, 25, 30))   # James's real teams, Dime's


@pytest.mark.unit
def test_a_call_waits_for_the_answer_and_resends_with_the_same_key(restate):
    restate.answers = [httpx.ConnectError("refused"), (503, {"message": "starting"}), (200, {"outcome": "stored"})]
    got = run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="pickup-9-schedule"))
    assert got == PickupAnswer(outcome="stored")
    assert [str(r.url) for r in restate.requests] == ["http://restate:8080/Pickup/9/schedule"] * 3
    assert {r.headers["idempotency-key"] for r in restate.requests} == {"pickup-9-schedule"}


@pytest.mark.unit
def test_a_call_is_signed_as_the_flows_service_checks_it(restate, monkeypatch):
    """The flows service runs only commands the backend signed (cron-runner's internal/flows/command.go,
    whose test checks this same vector): the body goes as signed, compact JSON."""
    from pydantic import SecretStr
    monkeypatch.setattr(flows_client.settings, "pipeline_api_token", SecretStr("test-token"))
    assert flows_client.sign("Pickup", 9, "schedule", b'{"team_id":21}') == (
        "v1=03903f207ee5db7781af610ab5a164328a66a9777e9ab93fc6b4ed8c490729b7")
    restate.answers = [(200, {"outcome": "stored"})]
    run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(add_name="Nikola Jokić"), idempotency_key="pickup-9-schedule"))
    sent = restate.requests[0]
    assert sent.headers["content-type"] == "application/json"
    assert SchedulePickup.model_validate_json(sent.content) == write_req(add_name="Nikola Jokić")
    assert sent.headers["x-cv-command"] == flows_client.sign("Pickup", 9, "schedule", sent.content)


@pytest.mark.unit
def test_a_flow_that_gave_up_is_503_and_not_sent_again(restate):
    restate.answers = [(500, {"message": "write gave up after 3 attempts"})]
    with pytest.raises(flows_client.FlowsUnavailable) as exc:
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert exc.value.status_code == 503 and exc.value.error_code == "FLOWS_UNAVAILABLE"
    assert len(restate.requests) == 1


@pytest.mark.unit
def test_restate_out_of_reach_is_503_after_three_sends(restate):
    restate.answers = [httpx.ConnectError("refused")] * 3
    with pytest.raises(flows_client.FlowsUnavailable):
        run(flows_client.call(PICKUP_CANCEL, 9, CancelPickup(team_id=21), idempotency_key="k"))
    assert len(restate.requests) == 3


@pytest.mark.unit
def test_a_call_that_timed_out_is_not_sent_again(restate):
    restate.answers = [httpx.ReadTimeout("no answer")]
    with pytest.raises(flows_client.FlowsUnavailable):
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert len(restate.requests) == 1   # Restate has it: the same key would only wait on it again


@pytest.mark.unit
@pytest.mark.parametrize("body", [b"", b"<html>proxy</html>", b"[1, 2]", b"{}", b'{"outcome": "a word of a later catalog"}'])
def test_an_answer_that_is_not_the_commands_is_503(monkeypatch, body):
    def handle(request):
        return httpx.Response(200, content=body)
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(flows_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    with pytest.raises(flows_client.FlowsUnavailable):
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))


# ---- commands --------------------------------------------------------------------------------


@pytest.mark.unit
def test_schedule_takes_an_id_first_and_returns_the_stored_row(direct_db, monkeypatch):
    calls = []

    async def call(command, key, message, *, idempotency_key):
        calls.append((command, key, message, idempotency_key))
        return over_the_wire(pickup_flow.answer("stored", row(id=key)))
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 41)
    monkeypatch.setattr(flows_client, "call", call)
    stored = run(pickup_flow.schedule(write_req()))
    assert calls == [(PICKUP_SCHEDULE, 41, write_req(), "pickup-41-schedule")]
    assert stored.id == 41 and stored.add.name == "Victor Wembanyama" and stored.status == "pending"


@pytest.mark.unit
def test_schedule_raises_the_duplicate_the_write_step_found(direct_db, monkeypatch):
    async def call(*a, **kw):
        return PickupAnswer(outcome="duplicate", error={"error_code": "SCHEDULED_PICKUP_DUPLICATE", "message": "x"})
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 42)
    monkeypatch.setattr(flows_client, "call", call)
    with pytest.raises(svc.ScheduledPickupDuplicate):
        run(pickup_flow.schedule(write_req()))


UNUSABLE = [
    {"outcome": "stored"},                                       # the catalog's shape, but no pickup in it
    {"outcome": "stored", "pickup": {}},                         # ... or something that isn't one
    {"outcome": "attempted", "pickup": {"id": 43}},              # another step's outcome
    {"outcome": "conflict", "error": {"error_code": "SCHEDULED_PICKUP_ID_TAKEN", "message": "x"}},
    {"outcome": "refused"},                                      # refused, and not why
]


@pytest.mark.unit
@pytest.mark.parametrize("body", UNUSABLE)
def test_an_answer_the_desk_cannot_use_is_settled_as_a_lost_one(direct_db, monkeypatch, body):
    async def call(*a, **kw):
        return PickupAnswer.model_validate(body)
    seen = []
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 43)
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_settle", lambda pickup_id, req, now: seen.append(pickup_id) or row(id=pickup_id))
    assert run(pickup_flow.schedule(write_req())).id == 43
    assert seen == [43]


@pytest.mark.unit
@pytest.mark.parametrize("settled, reason, kept", [
    ("pending", None, True),                    # the write got in: the Pickup object times it
    ("executed", None, True),                   # ... and already made it, inside the wait
    ("cancelled", "user", True),                # ... and the owner already cancelled it
    ("cancelled", "flows_unavailable", False),  # it didn't, and now never will
])
def test_a_lost_answer_is_settled_in_the_database(direct_db, monkeypatch, settled, reason, kept):
    async def call(*a, **kw):
        raise flows_client.FlowsUnavailable()
    seen = []
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 43)
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_settle", lambda pickup_id, req, now: seen.append(pickup_id) or row(
        id=pickup_id, status=settled, reason=reason))
    if kept:   # the desk gets the stored row
        assert run(pickup_flow.schedule(write_req())).id == 43
    else:      # it didn't, and now never will
        with pytest.raises(flows_client.FlowsUnavailable):
            run(pickup_flow.schedule(write_req()))
    assert seen == [43]


@pytest.mark.unit
@pytest.mark.parametrize("found", [row(id=43, team_id=24), row(id=43, drop_player_id=7),
                                   row(id=43, scoring_period_id=63), row(id=43, made_by_autopilot=True)])
def test_a_lost_answer_never_hands_back_another_pickup_under_its_id(direct_db, monkeypatch, found):
    """Another pickup took the id before this command's write got in: the desk is told it wasn't
    stored, never given (or a Dime chip linked to) that pickup."""
    async def call(*a, **kw):
        raise flows_client.FlowsUnavailable()
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 43)
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_settle", lambda pickup_id, req, now: found)
    with pytest.raises(flows_client.FlowsUnavailable):
        run(pickup_flow.schedule(write_req()))


@pytest.mark.unit
def test_a_caller_cancelled_while_the_settle_waits_for_the_database_leaves_it_running(monkeypatch):
    """The answer was lost, and the check-in's deadline cancels the schedule while the settle waits
    for a database slot: the settle runs once the slot comes."""
    waiting, slot = asyncio.Event(), asyncio.Event()

    async def run_db(name, fn, *args, **kwargs):
        if name == "pickup_flow.settle":
            waiting.set()
            await slot.wait()
        return fn(*args, **kwargs)

    async def call(*a, **kw):
        raise flows_client.FlowsUnavailable()
    seen = []
    monkeypatch.setattr(pickup_flow, "run_db", run_db)
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 46)
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_settle", lambda pickup_id, req, now: seen.append(pickup_id) or row(
        id=pickup_id, status="cancelled", reason="flows_unavailable"))

    async def give_up():
        task = asyncio.create_task(pickup_flow.schedule(write_req()))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen == []
        slot.set()
        await asyncio.gather(*pickup_flow._settling)
    run(give_up())
    assert seen == [46] and not pickup_flow._settling


@pytest.mark.unit
def test_a_command_the_caller_gave_up_on_is_settled_all_the_same(direct_db, monkeypatch):
    """A check-in's deadline cancels the schedule with the command out: the settle still runs."""
    out = asyncio.Event()

    async def call(*a, **kw):
        out.set()
        await asyncio.sleep(60)
    seen = []
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 44)
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_settle", lambda pickup_id, req, now: seen.append(pickup_id) or row(
        id=pickup_id, status="cancelled", reason="flows_unavailable"))

    async def give_up():
        task = asyncio.create_task(pickup_flow.schedule(write_req()))
        await out.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(give_up())
    assert seen == [44]


@pytest.mark.unit
def test_schedule_raises_the_refusal_the_write_step_found(direct_db, monkeypatch):
    async def call(*a, **kw):
        return PickupAnswer(outcome="refused", error={"error_code": "SCHEDULED_PICKUP_INVALID", "message": "lane",
                                                      "data": {"reason": "drop_is_lane_holder", "player_id": 7}})
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 45)
    monkeypatch.setattr(flows_client, "call", call)
    with pytest.raises(svc.ScheduledPickupInvalid) as got:
        run(pickup_flow.schedule(write_req()))
    assert got.value.data == {"reason": "drop_is_lane_holder", "player_id": 7}


# ---- steps -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_due_at_is_the_later_of_the_first_attempt_and_the_retry():
    first = NOW + timedelta(hours=2)
    assert pickup_flow.due_at(row(not_before_at=first)) == first
    assert pickup_flow.due_at(row(not_before_at=first, next_attempt_at=first + timedelta(minutes=10))) == (
        first + timedelta(minutes=10))
    assert pickup_flow.due_at(row(not_before_at=first, next_attempt_at=NOW)) == first
    assert pickup_flow.due_at(row(status="executed")) is None


@pytest.mark.unit
def test_write_stores_and_answers_when_to_fire(pilot, monkeypatch):
    stored = []
    monkeypatch.setattr(pickup_flow, "_store", lambda pickup_id, req, now: stored.append(pickup_id) or row(id=pickup_id))
    got = run(pickup_flow.write(41, write_req()))
    assert stored == [41] and got.outcome == "stored" and got.pickup["id"] == 41
    assert got.due_at == NOW + timedelta(hours=2)


@pytest.mark.unit
def test_write_refuses_a_team_outside_the_pilot(pilot, monkeypatch):
    from core.errors import AuthorizationError
    monkeypatch.setattr(pickup_flow, "_store", lambda *a: pytest.fail("stored"))
    for team in (23, 25, 30):
        with pytest.raises(AuthorizationError):
            run(pickup_flow.write(41, write_req(team_id=team)))


@pytest.mark.unit
def test_write_refuses_everyone_once_the_pilot_is_off(pilot, monkeypatch):
    """Removing RESTATE_INGRESS_URL fences a command still in flight: its write stores nothing."""
    from core.errors import AuthorizationError
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", None)
    monkeypatch.setattr(pickup_flow, "_store", lambda *a: pytest.fail("stored"))
    with pytest.raises(AuthorizationError):
        run(pickup_flow.write(41, write_req(team_id=21)))


@pytest.mark.unit
def test_write_answers_conflict_for_an_id_the_sequence_never_handed_out(pilot, monkeypatch):
    monkeypatch.setattr(pickup_flow, "_handed_out", lambda pickup_id: False)
    monkeypatch.setattr(pickup_flow, "_store", lambda *a: pytest.fail("stored"))
    got = run(pickup_flow.write(10**9, write_req()))
    assert got.outcome == "conflict" and got.error.error_code == "SCHEDULED_PICKUP_ID_TAKEN"


@pytest.mark.unit
def test_write_answers_a_refusal_for_a_lane_holder(pilot, monkeypatch):
    def refuse(pickup_id, req, now):
        raise svc._invalid("drop_is_lane_holder", "lane", req.drop_player_id)
    monkeypatch.setattr(pickup_flow, "_store", refuse)
    got = run(pickup_flow.write(41, write_req(drop_player_id=4594268)))
    assert got.outcome == "refused" and got.pickup is None and got.due_at is None
    assert got.error.error_code == "SCHEDULED_PICKUP_INVALID"
    assert got.error.data == {"reason": "drop_is_lane_holder", "player_id": 4594268}


@pytest.mark.unit
@pytest.mark.parametrize("found", [row(id=41, team_id=24), row(id=41, user_id=36), row(id=41, add_player_id=1),
                                   row(id=41, drop_player_id=7), row(id=41, scoring_period_id=63),
                                   row(id=41, made_by_autopilot=True), row(id=41, timed_by="events")])
def test_write_answers_conflict_for_an_id_stored_for_someone_else(pilot, monkeypatch, found):
    monkeypatch.setattr(pickup_flow, "_store", lambda pickup_id, req, now: found)
    got = run(pickup_flow.write(41, write_req()))
    assert got.outcome == "conflict" and got.pickup is None and got.due_at is None


@pytest.mark.unit
def test_write_keeps_the_cancelled_row_a_lost_answer_left(pilot, monkeypatch):
    monkeypatch.setattr(pickup_flow, "_store",
                        lambda pickup_id, req, now: row(id=41, status="cancelled", reason="flows_unavailable"))
    got = run(pickup_flow.write(41, write_req()))
    assert got.outcome == "stored" and got.pickup["status"] == "cancelled" and got.due_at is None   # nothing to time


@pytest.mark.unit
def test_write_answers_a_duplicate_instead_of_raising(pilot, monkeypatch):
    def dup(pickup_id, req, now):
        raise svc.ScheduledPickupDuplicate()
    monkeypatch.setattr(pickup_flow, "_store", dup)
    got = run(pickup_flow.write(41, write_req()))
    assert got.outcome == "duplicate" and got.pickup is None and got.due_at is None
    assert got.error.error_code == "SCHEDULED_PICKUP_DUPLICATE"


@pytest.mark.unit
@pytest.mark.parametrize("found, outcome", [
    (("pending", row(status="cancelled")), "cancelled"),
    (("executed", row(status="executed")), "not_pending"),
    (("in_progress", row(reason="in_progress")), "in_progress"),
    (None, "not_found"),
])
def test_cancel_step_answers_what_the_cancel_found(direct_db, monkeypatch, found, outcome):
    monkeypatch.setattr(pickup_flow, "_timed_by", lambda team_id, pickup_id: "restate")
    monkeypatch.setattr(pickup_flow, "_cancel_pickup", lambda team_id, pickup_id, now: found)
    got = run(pickup_flow.cancel_step(9, 21))
    assert got.outcome == outcome
    assert got.due_at == (NOW + timedelta(hours=2) if outcome == "in_progress" else None)


@pytest.mark.unit
@pytest.mark.parametrize("timed_by", ["events", None])
def test_cancel_step_leaves_rows_the_object_does_not_time(direct_db, monkeypatch, timed_by):
    monkeypatch.setattr(pickup_flow, "_timed_by", lambda team_id, pickup_id: timed_by)
    monkeypatch.setattr(pickup_flow, "_cancel_pickup", lambda *a: pytest.fail("cancelled"))
    assert run(pickup_flow.cancel_step(9, 21)).outcome == "not_found"


@pytest.mark.unit
@pytest.mark.parametrize("body", [None, {"outcome": "cancelled"}, {"outcome": "cancelled", "pickup": {}},
                                  {"outcome": "stored", "pickup": {"id": 9}}])
def test_a_cancel_restate_does_not_answer_cancels_the_row_here(direct_db, monkeypatch, body):
    """The owner can always call a pickup off: with Restate's door down (or an answer the desk can't
    use), the row is cancelled as the object's step would, and the timer the object still holds finds
    it ended."""
    async def call(*a, **kw):
        if body is None:
            raise flows_client.FlowsUnavailable()
        return PickupAnswer.model_validate(body)
    cancelled = []
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_timed_by", lambda team_id, pickup_id: "restate")
    monkeypatch.setattr(pickup_flow, "_cancel_pickup", lambda team_id, pickup_id, now: cancelled.append(
        (team_id, pickup_id)) or ("pending", row(status="cancelled")))
    outcome, stored = run(pickup_flow.cancel(21, 9))
    assert cancelled == [(21, 9)] and outcome == stored.status == "cancelled"


@pytest.mark.unit
def test_a_cancel_restate_answers_is_its_answer(direct_db, monkeypatch):
    async def call(command, key, message, *, idempotency_key):
        assert (command, key, message) == (PICKUP_CANCEL, 9, CancelPickup(team_id=21))
        return over_the_wire(pickup_flow.answer("cancelled", row(status="cancelled")))
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_cancel_pickup", lambda *a: pytest.fail("cancelled here"))
    outcome, stored = run(pickup_flow.cancel(21, 9))
    assert (outcome, stored.id, stored.add.name) == ("cancelled", 9, "Victor Wembanyama")


@pytest.mark.unit
def test_a_cancel_of_nothing_is_an_answer_too(direct_db, monkeypatch):
    async def call(*a, **kw):
        return PickupAnswer(outcome="not_found")
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(pickup_flow, "_timed_by", lambda *a: pytest.fail("looked here"))
    assert run(pickup_flow.cancel(21, 9)) == ("not_found", None)


@pytest.fixture
def attempts(direct_db, monkeypatch):
    from services import clock_jobs
    h = SimpleNamespace(claims=[], claimed=[], attempted=[], emailed=[], held_back=[], after=row(), result="executed")

    def claim(now, limit, ids=None, lane_ids=(), timed_by="events"):
        h.claims.append((ids, timed_by))
        return list(h.claimed)

    async def attempt_claimed(r, now):
        h.attempted.append(r.id)
        if h.result is None:
            return None
        return PickupResult(pickup_id=r.id, team_id=r.team_id, user_id=r.user_id, outcome=h.result,
                            add=ScheduledPickupPlayer(player_id=WEMBY, name="Victor Wembanyama"),
                            nba_date=DAY, scoring_period_id=62)

    async def email_settled(out, results, service=None):
        h.emailed.append([r.outcome for r in results])

    monkeypatch.setattr(pickup_flow, "_claim_due", claim)
    monkeypatch.setattr(pickup_flow, "_get", lambda pickup_id: h.after)
    monkeypatch.setattr(pickup_flow, "_hold_back", lambda pickup_id, now, until: h.held_back.append(pickup_id) or 1)
    monkeypatch.setattr(svc.ScheduledPickupService, "attempt_claimed", staticmethod(attempt_claimed))
    monkeypatch.setattr(clock_jobs, "email_settled", email_settled)
    monkeypatch.setattr(pickup_flow.settings, "roster_writes_enabled", True)
    return h


@pytest.mark.unit
def test_attempt_claims_only_its_own_row_as_restate_and_emails_what_settled(attempts):
    h = attempts
    h.claimed, h.after = [row(attempts=1)], row(status="executed", attempts=1)
    got = run(pickup_flow.attempt(9))
    assert h.claims == [([9], "restate")] and h.attempted == [9] and h.emailed == [["executed"]]
    assert got.outcome == "attempted" and got.due_at is None and got.pickup["status"] == "executed"


@pytest.mark.unit
def test_a_deferred_attempt_answers_its_retry_time(attempts):
    h = attempts
    retry = NOW + timedelta(hours=2, minutes=10)
    h.claimed, h.result = [row(attempts=1)], "deferred"
    h.after = row(attempts=1, next_attempt_at=retry, reason="espn_busy")
    got = run(pickup_flow.attempt(9))
    assert got.outcome == "attempted" and got.due_at == retry


@pytest.mark.unit
def test_nothing_claimed_answers_waiting_or_settled(attempts):
    h = attempts
    h.after = row(next_attempt_at=NOW + timedelta(hours=3))   # not due yet, or another attempt holds it
    got = run(pickup_flow.attempt(9))
    assert (got.outcome, got.due_at, h.attempted, h.emailed) == ("waiting", NOW + timedelta(hours=3), [], [])
    h.after = row(status="executed")                          # a rerun of the step after it settled
    got = run(pickup_flow.attempt(9))
    assert (got.outcome, got.due_at, h.emailed) == ("settled", None, [])
    h.after = None
    assert run(pickup_flow.attempt(9)).outcome == "not_found"


@pytest.mark.unit
def test_with_roster_writes_off_the_row_waits_without_an_attempt(attempts, monkeypatch):
    h = attempts
    monkeypatch.setattr(pickup_flow.settings, "roster_writes_enabled", False)
    h.after = row(next_attempt_at=NOW + timedelta(minutes=10), reason="writes_disabled")
    got = run(pickup_flow.attempt(9))
    assert h.held_back == [9] and h.claims == [] and got.outcome == "waiting"
