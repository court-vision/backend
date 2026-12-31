"""
Scheduled pickups as a durable flow (Backboard row `restate-flows`): the commands the desk's routes send to the Pickup object (services/clients/flows_client.py, services/steps/pickup_flow.py) and the steps
the flows service calls back (api/v1/internal/flows.py). The database and Restate are faked here;
tests/integration/test_pickup_flow_integration.py runs the steps on a real Postgres.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from cv_core.flows import signature
from schemas.flows import ASK_LOOK, PICKUP_CANCEL, PICKUP_SCHEDULE, CancelPickup, Look, PickupAnswer, SchedulePickup
from schemas.scheduled_pickup import PickupResult, ScheduledPickupPlayer
from services.clients import flows_client
from services.steps import pickup_flow
from services.moves import scheduled_pickup_service as svc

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
                created_at=NOW, updated_at=NOW, executed_at=None, made_by_autopilot=False, start_over_idle=False)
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
    """Restate is there to be called, and the database runs in place."""
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(pickup_flow, "run_db", direct_run_db)


@pytest.fixture
def handed_out(direct_db, monkeypatch):
    """Every id is one the sequence handed out."""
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
    monkeypatch.setattr(flows_client, "PAUSES", (0, 0))
    return seen


@pytest.mark.unit
def test_with_no_restate_a_step_runs_here_in_development_and_is_an_outage_anywhere_else(monkeypatch):
    async def step():
        return PickupAnswer(outcome="stored")
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", None)
    monkeypatch.setattr(flows_client.settings, "railway_environment_name", None)

    def command():
        return run(flows_client.run(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k", step=step))
    assert command().outcome == "stored"
    monkeypatch.setattr(flows_client.settings, "railway_environment_name", "production")
    with pytest.raises(flows_client.FlowsUnavailable) as exc:
        command()
    assert not exc.value.maybe_taken


@pytest.mark.unit
@pytest.mark.parametrize("answers, maybe_taken", [
    ([httpx.ConnectError("refused")] * 3, False),                              # it never left
    ([httpx.ConnectError("refused"), httpx.ReadTimeout("no answer")], True),   # the second send did
    ([httpx.ReadError("reset")] * 3, True),
    ([(500, {"message": "gave up"})], True),
    ([(404, {"message": "service 'Pickup' not found"})], False),               # no such handler: nothing ran
    ([httpx.ReadError("reset"), (404, {"message": "not found"})], True),       # but the send before may have
])
def test_a_failed_call_says_whether_restate_may_have_it(restate, answers, maybe_taken):
    restate.answers = answers
    with pytest.raises(flows_client.FlowsUnavailable) as exc:
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert exc.value.maybe_taken is maybe_taken


@pytest.mark.unit
def test_a_send_is_signed_waits_for_nothing_and_never_raises(restate, monkeypatch):
    monkeypatch.setattr(flows_client.settings, "pipeline_api_token", SecretStr("test-token"))
    restate.answers = [(503, {"message": "starting"}), (202, {"invocationId": "inv_1", "status": "Accepted"})]
    assert run(flows_client.send(ASK_LOOK, 21, Look(why="check-in 5 ended"), idempotency_key="look-5"))
    first, second = restate.requests
    assert str(first.url) == str(second.url) == "http://restate:8080/Ask/21/look/send"
    assert second.headers["idempotency-key"] == "look-5"
    assert second.headers["x-cv-command"] == signature("test-token", "Ask", 21, "look", second.content)
    restate.answers = [httpx.ConnectError("refused")] * 3
    assert run(flows_client.send(ASK_LOOK, 21, Look(why="x"), idempotency_key="k")) is False
    restate.answers, before = [(404, {"message": "not found"})], len(restate.requests)
    assert run(flows_client.send(ASK_LOOK, 21, Look(why="x"), idempotency_key="k")) is False
    assert len(restate.requests) == before + 1      # not served (yet): nothing to send again
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", None)
    assert run(flows_client.send(ASK_LOOK, 21, Look(why="x"), idempotency_key="k")) is False


@pytest.mark.unit
def test_a_call_waits_for_the_answer_and_resends_with_the_same_key(restate):
    restate.answers = [httpx.ConnectError("refused"), (503, {"message": "starting"}), (200, {"outcome": "stored"})]
    got = run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="pickup-9-schedule"))
    assert got == PickupAnswer(outcome="stored")
    assert [str(r.url) for r in restate.requests] == ["http://restate:8080/Pickup/9/schedule"] * 3
    assert {r.headers["idempotency-key"] for r in restate.requests} == {"pickup-9-schedule"}


@pytest.mark.unit
def test_a_call_is_signed_as_the_flows_service_checks_it(restate, monkeypatch):
    """The flows service runs only commands the backend signed (gofer's internal/flows/command.go,
    whose test checks this same vector): the body goes as signed, compact JSON."""
    monkeypatch.setattr(flows_client.settings, "pipeline_api_token", SecretStr("test-token"))
    assert signature("test-token", "Pickup", 9, "schedule", b'{"team_id":21}') == (
        "v1=03903f207ee5db7781af610ab5a164328a66a9777e9ab93fc6b4ed8c490729b7")
    restate.answers = [(200, {"outcome": "stored"})]
    run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(add_name="Nikola Jokić"), idempotency_key="pickup-9-schedule"))
    sent = restate.requests[0]
    assert sent.headers["content-type"] == "application/json"
    assert SchedulePickup.model_validate_json(sent.content) == write_req(add_name="Nikola Jokić")
    assert sent.headers["x-cv-command"] == signature("test-token", "Pickup", 9, "schedule", sent.content)


@pytest.mark.unit
def test_a_flow_that_gave_up_is_503_and_not_sent_again(restate):
    restate.answers = [(500, {"message": "write gave up after 3 attempts"})]
    with pytest.raises(flows_client.FlowsUnavailable) as exc:
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert exc.value.status_code == 503 and exc.value.error_code == "FLOWS_UNAVAILABLE"
    assert len(restate.requests) == 1


@pytest.mark.unit
def test_restate_out_of_reach_is_503_after_the_last_send(restate):
    restate.answers = [httpx.ConnectError("refused")] * 3
    with pytest.raises(flows_client.FlowsUnavailable):
        run(flows_client.call(PICKUP_CANCEL, 9, CancelPickup(team_id=21), idempotency_key="k"))
    assert len(restate.requests) == 3


@pytest.fixture
def clock(monkeypatch):
    """The client's clock, which only its own pauses move. `waited` is each of them."""
    state = SimpleNamespace(now=100.0, waited=[])

    async def sleep(seconds):
        state.waited.append(seconds)
        state.now += seconds
    monkeypatch.setattr(flows_client.time, "monotonic", lambda: state.now)
    monkeypatch.setattr(flows_client.asyncio, "sleep", sleep)
    return state


PAUSES = flows_client.PAUSES


@pytest.mark.unit
def test_a_command_sent_while_restate_restarts_waits_for_it(restate, clock, monkeypatch):
    """Seen Dec 22: 5 seconds without a connection, then 2 of a server that isn't ready."""
    monkeypatch.setattr(flows_client, "PAUSES", PAUSES)
    began = clock.now

    def answer(request):
        restate.requests.append(request)
        if clock.now < began + 5:
            raise httpx.ConnectError("refused")
        return httpx.Response(503 if clock.now < began + 7 else 200, json={"outcome": "stored"})
    monkeypatch.setattr(flows_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    got = run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert got.outcome == "stored" and clock.now - began <= 10
    # A later send is given only what is left of the command's time
    allowed = [request.extensions["timeout"]["read"] for request in restate.requests]
    assert allowed[0] == 15 and allowed[-1] == pytest.approx(15 - (clock.now - began))


@pytest.mark.unit
def test_nothing_is_sent_that_its_step_would_find_too_late(restate, clock, monkeypatch):
    monkeypatch.setattr(flows_client, "PAUSES", (6, 6, 6))
    restate.answers = [httpx.ConnectError("refused")] * 4
    with pytest.raises(flows_client.FlowsUnavailable) as exc:
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    # Nor is a pause waited out for it: the web app stops waiting for us after the same 15 seconds
    assert len(restate.requests) == 3 and clock.waited == [0.0, 6, 6]
    assert exc.value.maybe_taken is False


@pytest.mark.unit
def test_connections_that_hang_dont_take_longer_than_the_command_has(restate, clock, monkeypatch):
    monkeypatch.setattr(flows_client, "PAUSES", PAUSES)
    began = clock.now

    def answer(request):
        restate.requests.append(request)
        clock.now += request.extensions["timeout"]["connect"]
        raise httpx.ConnectTimeout("no answer")
    monkeypatch.setattr(flows_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    with pytest.raises(flows_client.FlowsUnavailable):
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert len(restate.requests) == 4 and clock.now - began <= 15


@pytest.mark.unit
def test_a_call_that_timed_out_is_not_sent_again(restate):
    restate.answers = [httpx.ReadTimeout("no answer")]
    with pytest.raises(flows_client.FlowsUnavailable):
        run(flows_client.call(PICKUP_SCHEDULE, 9, write_req(), idempotency_key="k"))
    assert len(restate.requests) == 1   # Restate has it: the same key would only wait on it again


@pytest.mark.unit
@pytest.mark.parametrize("body", [b"", b"<html>proxy</html>", b"[1, 2]", b"{}", b'{"outcome": "a word of a later build"}'])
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

    # What has to hear its id first can still stop it
    async def before_send(pickup_id):
        raise RuntimeError(f"{pickup_id} can't be named")
    with pytest.raises(RuntimeError, match="41 can't be named"):
        run(pickup_flow.schedule(write_req(), before_send))
    assert len(calls) == 1


@pytest.mark.unit
def test_schedule_raises_the_duplicate_the_write_step_found(direct_db, monkeypatch):
    async def call(*a, **kw):
        return PickupAnswer(outcome="duplicate", error={"error_code": "SCHEDULED_PICKUP_DUPLICATE", "message": "x"})
    monkeypatch.setattr(pickup_flow, "_next_id", lambda: 42)
    monkeypatch.setattr(flows_client, "call", call)
    with pytest.raises(svc.ScheduledPickupDuplicate):
        run(pickup_flow.schedule(write_req()))


UNUSABLE = [
    {"outcome": "stored"},                                       # a PickupAnswer, but no pickup in it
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
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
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
def test_write_stores_and_answers_when_to_fire(handed_out, monkeypatch):
    stored = []
    monkeypatch.setattr(pickup_flow, "_store", lambda pickup_id, req, now: stored.append(pickup_id) or row(id=pickup_id))
    got = run(pickup_flow.write(41, write_req()))
    assert stored == [41] and got.outcome == "stored" and got.pickup["id"] == 41
    assert got.due_at == NOW + timedelta(hours=2)


@pytest.mark.unit
def test_write_answers_conflict_for_an_id_the_sequence_never_handed_out(handed_out, monkeypatch):
    monkeypatch.setattr(pickup_flow, "_handed_out", lambda pickup_id: False)
    monkeypatch.setattr(pickup_flow, "_store", lambda *a: pytest.fail("stored"))
    got = run(pickup_flow.write(10**9, write_req()))
    assert got.outcome == "conflict" and got.error.error_code == "SCHEDULED_PICKUP_ID_TAKEN"


@pytest.mark.unit
def test_write_answers_a_refusal_for_a_lane_holder(handed_out, monkeypatch):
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
                                   row(id=41, made_by_autopilot=True)])
def test_write_answers_conflict_for_an_id_stored_for_someone_else(handed_out, monkeypatch, found):
    monkeypatch.setattr(pickup_flow, "_store", lambda pickup_id, req, now: found)
    got = run(pickup_flow.write(41, write_req()))
    assert got.outcome == "conflict" and got.pickup is None and got.due_at is None


@pytest.mark.unit
def test_write_keeps_the_cancelled_row_a_lost_answer_left(handed_out, monkeypatch):
    monkeypatch.setattr(pickup_flow, "_store",
                        lambda pickup_id, req, now: row(id=41, status="cancelled", reason="flows_unavailable"))
    got = run(pickup_flow.write(41, write_req()))
    assert got.outcome == "stored" and got.pickup["status"] == "cancelled" and got.due_at is None   # nothing to time


@pytest.mark.unit
def test_write_answers_a_duplicate_instead_of_raising(handed_out, monkeypatch):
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
    monkeypatch.setattr(pickup_flow, "_cancel_pickup", lambda team_id, pickup_id, now: found)
    got = run(pickup_flow.cancel_step(9, 21))
    assert got.outcome == outcome
    assert got.due_at == (NOW + timedelta(hours=2) if outcome == "in_progress" else None)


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
    monkeypatch.setattr(pickup_flow, "_cancel_pickup", lambda *a: pytest.fail("looked here"))
    assert run(pickup_flow.cancel(21, 9)) == ("not_found", None)


@pytest.fixture
def attempts(direct_db, monkeypatch):
    h = SimpleNamespace(claims=[], claimed=None, attempted=[], emailed=[], held_back=[], after=row(), result="executed")

    def claim(now, pickup_id):
        h.claims.append(pickup_id)
        return h.claimed

    async def attempt_claimed(r, now):
        h.attempted.append(r.id)
        if h.result is None:
            return None
        return PickupResult(pickup_id=r.id, team_id=r.team_id, user_id=r.user_id, outcome=h.result,
                            add=ScheduledPickupPlayer(player_id=WEMBY, name="Victor Wembanyama"),
                            nba_date=DAY, scoring_period_id=62)

    async def pickup_result(result):
        h.emailed.append(result.outcome)
        return True

    monkeypatch.setattr(pickup_flow, "_claim_due", claim)
    monkeypatch.setattr(pickup_flow, "_get", lambda pickup_id: h.after)
    monkeypatch.setattr(pickup_flow, "_hold_back", lambda pickup_id, now, until: h.held_back.append(pickup_id) or 1)
    monkeypatch.setattr(svc.ScheduledPickupService, "attempt_claimed", staticmethod(attempt_claimed))
    monkeypatch.setattr(pickup_flow.flow_emails, "pickup_result", pickup_result)
    monkeypatch.setattr(pickup_flow.settings, "roster_writes_enabled", True)
    return h


@pytest.mark.unit
def test_attempt_claims_its_own_row_and_emails_what_settled(attempts):
    h = attempts
    h.claimed, h.after = row(attempts=1), row(status="executed", attempts=1)
    got = run(pickup_flow.attempt(9))
    assert h.claims == [9] and h.attempted == [9] and h.emailed == ["executed"]
    assert got.outcome == "attempted" and got.due_at is None and got.pickup["status"] == "executed"


@pytest.mark.unit
def test_a_deferred_attempt_answers_its_retry_time(attempts):
    h = attempts
    retry = NOW + timedelta(hours=2, minutes=10)
    h.claimed, h.result = row(attempts=1), "deferred"
    h.after = row(attempts=1, next_attempt_at=retry, reason="espn_busy")
    got = run(pickup_flow.attempt(9))
    assert got.outcome == "attempted" and got.due_at == retry


@pytest.mark.unit
def test_nothing_claimed_answers_waiting_or_settled(attempts):
    h = attempts
    later = datetime.now(timezone.utc) + timedelta(hours=3)
    h.after = row(next_attempt_at=later)                      # not due yet, or another attempt holds it
    got = run(pickup_flow.attempt(9))
    assert (got.outcome, got.due_at, h.attempted, h.emailed) == ("waiting", later, [], [])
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
