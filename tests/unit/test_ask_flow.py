"""
What the user asks Dime to do at a time, as a durable flow (services/steps/ask_flow.py): the commands, and the
steps the flows service calls back. The rows and Restate are faked; the steps run on a real Postgres in
tests/integration/test_dime_asks_integration.py.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from schemas.flows import ASK_CANCEL, ASK_LOOK, ASK_SCHEDULE, AskAnswer, CancelAsk, ScheduleAsk
from services.steps import ask_flow
from services.clients import flows_client
from services.dime import asks

NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
AT = NOW + timedelta(hours=3)


def run(coro):
    return asyncio.run(coro)


def req(**kw):
    base = dict(ask_id=5, user_id=11, team_id=21, conversation_id=31, what="Start Wemby if he plays", due_at=AT,
                good_until=datetime.now(timezone.utc) + timedelta(seconds=10))
    return ScheduleAsk(**{**base, **kw})


def row(**kw):
    return SimpleNamespace(**{**dict(id=5, team_id_id=21, state=asks.PENDING, due_at=AT), **kw})


@pytest.fixture
def flow(monkeypatch):
    f = SimpleNamespace(rows={}, admitted=[], closed=[], calls=[], sent=[], answer=None, waited=[], looks=[], full=False)

    async def get(ask_id, user_id=None):
        return f.rows.get(ask_id)

    async def admit(ask_id, user_id, team_id, conversation_id, what, due_at, now, good_until):
        if ask_id not in f.rows:
            if f.full:
                return None
            f.admitted.append(ask_id)
            f.rows[ask_id] = row(id=ask_id, due_at=due_at)
        return f.rows[ask_id]

    async def close(ask_id, state, reason, now):
        if f.rows[ask_id].state != asks.PENDING:
            return False
        f.closed.append((ask_id, state, reason))
        f.rows[ask_id].state = state
        return True

    async def next_look(team_id, now):
        return min((r.due_at for r in f.rows.values() if r.state == asks.PENDING), default=None)

    async def waiting_of(team_id):
        return [r for r in f.rows.values() if r.state == asks.PENDING]

    async def run_team(team_id, now=None):
        f.looks.append(team_id)
        return {}

    async def call(command, key, message, *, idempotency_key):
        f.calls.append((command, key, message, idempotency_key))
        if isinstance(f.answer, Exception):
            raise f.answer
        return f.answer

    async def send(command, key, message, *, idempotency_key):
        f.sent.append((command, key, idempotency_key))
        return True

    async def wait_out(until):
        f.waited.append(until)

    for name, fn in (("get", get), ("admit", admit), ("close", close), ("next_look", next_look),
                     ("waiting_of", waiting_of), ("run_team", run_team)):
        monkeypatch.setattr(asks, name, fn)
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(flows_client, "send", send)
    monkeypatch.setattr(flows_client, "wait_out", wait_out)
    return f


# ---- commands --------------------------------------------------------------------------------


@pytest.mark.unit
def test_an_ask_is_sent_under_its_team_and_read_back(flow):
    flow.answer, flow.rows = AskAnswer(outcome="stored", due_at=AT), {5: row()}
    asked = req()
    assert run(ask_flow.schedule(asked)).id == 5
    assert flow.calls == [(ASK_SCHEDULE, 21, asked, "ask-5-schedule")] and flow.waited == []


@pytest.mark.unit
def test_a_team_with_all_it_may_have_waiting_is_told_so(flow):
    flow.answer = AskAnswer(outcome="limit", due_at=AT)
    assert run(ask_flow.schedule(req())) is None


@pytest.mark.unit
@pytest.mark.parametrize("answer", [flows_client.FlowsUnavailable(), AskAnswer(outcome="late")])
def test_an_unanswered_ask_is_read_from_the_database_once_that_is_final(flow, answer):
    flow.answer, asked = answer, req()
    with pytest.raises(flows_client.FlowsUnavailable):
        run(ask_flow.schedule(asked))
    flow.rows = {5: row()}
    assert run(ask_flow.schedule(asked)).id == 5 and flow.waited == [asked.good_until] * 2


@pytest.mark.unit
def test_an_ask_restate_never_had_fails_at_once(flow):
    flow.answer = flows_client._untaken()
    with pytest.raises(flows_client.FlowsUnavailable):
        run(ask_flow.schedule(req()))
    assert flow.waited == []


@pytest.mark.unit
def test_a_cancel_is_restate_s_answer_or_done_here_when_there_is_none(flow):
    flow.answer = AskAnswer(outcome="cancelled")
    assert run(ask_flow.cancel(21, 5)) is True
    ((command, key, message, _),) = flow.calls
    assert (command, key, message) == (ASK_CANCEL, 21, CancelAsk(ask_id=5)) and flow.closed == []
    flow.answer = AskAnswer(outcome="closed")
    assert run(ask_flow.cancel(21, 5)) is False
    flow.answer, flow.rows = flows_client.FlowsUnavailable(), {5: row()}
    assert run(ask_flow.cancel(21, 5)) is True and flow.closed == [(5, asks.CANCELLED, "user")]


@pytest.mark.unit
def test_a_check_in_s_end_is_told_only_to_a_team_with_an_ask_that_is_due(flow, monkeypatch):
    run(ask_flow.freed(21, 9))
    flow.rows = {5: row(due_at=datetime.now(timezone.utc) + timedelta(hours=1))}
    run(ask_flow.freed(21, 9))
    assert flow.sent == []
    flow.rows[6] = row(id=6, due_at=NOW - timedelta(days=30))
    run(ask_flow.freed(21, 9))
    assert flow.sent == [(ASK_LOOK, 21, "ask-look-checkin-9")]

    async def down(team_id):
        raise RuntimeError("database gone")
    monkeypatch.setattr(asks, "waiting_of", down)
    run(ask_flow.freed(21, 9))      # the check-in's end is never failed by this


# ---- steps -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_the_store_step_admits_once_and_says_when_to_look(flow):
    got = run(ask_flow.store(21, req()))
    assert (got.outcome, got.due_at) == ("stored", AT)
    late = req(good_until=NOW - timedelta(days=1))
    assert run(ask_flow.store(21, late)).outcome == "stored" and flow.admitted == [5]    # the step again


@pytest.mark.unit
def test_the_store_step_past_its_caller_or_the_limit_or_for_another_team_stores_nothing(flow):
    assert run(ask_flow.store(21, req(good_until=NOW - timedelta(days=1)))).outcome == "late"
    assert run(ask_flow.store(24, req())).outcome == "not_found"
    flow.full = True
    assert run(ask_flow.store(21, req())).outcome == "limit" and flow.admitted == []


@pytest.mark.unit
def test_the_cancel_step(flow):
    assert run(ask_flow.cancel_step(21, CancelAsk(ask_id=5))).outcome == "not_found"
    flow.rows = {5: row(), 6: row(id=6, due_at=AT + timedelta(hours=1)), 7: row(id=7, state=asks.STARTED)}
    assert run(ask_flow.cancel_step(24, CancelAsk(ask_id=5))).outcome == "not_found"      # another team's
    got = run(ask_flow.cancel_step(21, CancelAsk(ask_id=5)))
    assert (got.outcome, got.due_at) == ("cancelled", AT + timedelta(hours=1))
    assert run(ask_flow.cancel_step(21, CancelAsk(ask_id=5))).outcome == "cancelled"      # the step again
    assert run(ask_flow.cancel_step(21, CancelAsk(ask_id=7))).outcome == "closed"


@pytest.mark.unit
def test_a_look_runs_the_team_s_asks_and_says_when_to_look_next(flow):
    flow.rows = {6: row(id=6)}
    got = run(ask_flow.run(21))
    assert flow.looks == [21] and (got.outcome, got.due_at) == ("looked", AT)
