"""
What the user asks Dime to do at a time, as a durable flow (services/steps/ask_flow.py): the commands, and the
steps the flows service calls back. The rows and Restate are faked; the steps run on a real Postgres in
tests/integration/test_dime_asks_integration.py.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import NotFoundError
from schemas.flows import ASK_CALL_OFF, ASK_LOOK, ASK_TAKE, AskAnswer, CancelAsk, ScheduleAsk, TakeAsk
from services.steps import ask_flow
from services.clients import flows_client
from services.dime import asks

NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
AT = NOW + timedelta(hours=3)


def run(coro):
    return asyncio.run(coro)


ASKED = dict(ask_id=5, user_id=11, conversation_id=31, what="Start Wemby if he plays", due_at=AT)


def row(**kw):
    return SimpleNamespace(**{**dict(id=5, team_id_id=21, state=asks.PENDING, due_at=AT), **kw})


@pytest.fixture
def flow(monkeypatch):
    f = SimpleNamespace(rows={}, admitted=[], closed=[], calls=[], sent=[], answer=None, looks=[], gone=False)

    async def get(ask_id, user_id=None):
        return f.rows.get(ask_id)

    async def admit(team_id, req, now):
        if f.gone:
            return None
        if req.ask_id not in f.rows:
            f.admitted.append(req.ask_id)
            f.rows[req.ask_id] = row(id=req.ask_id, team_id_id=team_id, due_at=req.due_at)
        return f.rows[req.ask_id]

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

    async def hand_over(command, key, message, *, idempotency_key, step):
        f.calls.append((command, key, message, idempotency_key))
        if isinstance(f.answer, Exception):
            raise f.answer
        return flows_client.HandedOver(f.answer)

    async def send(command, key, message, *, idempotency_key):
        f.sent.append((command, key, idempotency_key))
        return True

    for name, fn in (("get", get), ("admit", admit), ("close", close), ("next_look", next_look),
                     ("waiting_of", waiting_of), ("run_team", run_team)):
        monkeypatch.setattr(asks, name, fn)
    monkeypatch.setattr(flows_client, "hand_over", hand_over)
    monkeypatch.setattr(flows_client, "send", send)
    return f


# ---- commands --------------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("answer", [AskAnswer(outcome="stored", due_at=AT), None])
def test_an_ask_is_saved_once_restate_has_it(flow, answer):
    flow.answer, asked = answer, TakeAsk(**ASKED, move={"add": {"espn_id": 5104157}})
    run(ask_flow.schedule(21, asked))
    assert flow.calls == [(ASK_TAKE, 21, asked, "ask-5")] and flow.rows == {}


@pytest.mark.unit
@pytest.mark.parametrize("answer, error", [(AskAnswer(outcome="not_found"), NotFoundError),
                                           (flows_client._untaken(), flows_client.FlowsUnavailable)])
def test_an_ask_that_is_not_saved(flow, answer, error):
    flow.answer = answer
    with pytest.raises(error):
        run(ask_flow.schedule(21, TakeAsk(**ASKED)))


@pytest.mark.unit
def test_a_cancel_is_restate_s_answer_or_done_here_when_there_is_none(flow):
    flow.answer = AskAnswer(outcome="cancelled")
    assert run(ask_flow.cancel(21, 5)) is True and run(ask_flow.cancel(21, 5)) is True
    (command, key, message, first), (_, _, _, second) = flow.calls
    assert (command, key, message) == (ASK_CALL_OFF, 21, CancelAsk(ask_id=5)) and first != second and flow.closed == []
    flow.answer = AskAnswer(outcome="closed")
    assert run(ask_flow.cancel(21, 5)) is False
    for silence in (flows_client.FlowsUnavailable(), None):
        flow.answer, flow.rows, flow.closed = silence, {5: row()}, []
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
def test_the_write_admits_once_and_says_when_to_look(flow):
    for _ in range(2):      # the step again
        got = run(ask_flow.write(21, TakeAsk(**ASKED)))
        assert (got.outcome, got.due_at) == ("stored", AT) and flow.admitted == [5]
    assert run(ask_flow.write(24, TakeAsk(**ASKED))).outcome == "not_found"      # the id is another team's
    flow.gone = True
    assert run(ask_flow.write(21, TakeAsk(**ASKED))).outcome == "not_found"


@pytest.mark.unit
def test_what_was_sent_before_the_new_command_still_ends_with_its_caller(flow):
    """Its caller waited, and then took the database for final."""
    late = ScheduleAsk(**ASKED, team_id=21, good_until=NOW - timedelta(days=1))
    assert run(ask_flow.store(21, late)).outcome == "late" and flow.admitted == []
    in_time = late.model_copy(update={"good_until": datetime.now(timezone.utc) + timedelta(seconds=10)})
    assert run(ask_flow.store(21, in_time)).outcome == "stored"
    assert run(ask_flow.store(21, late)).outcome == "stored" and flow.admitted == [5]      # the step again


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
