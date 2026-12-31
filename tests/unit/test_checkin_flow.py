"""
services/steps/checkin_flow.py: who runs a claimed check-in. Restate, and the step it asks for; this process when
there is no Restate. The run itself is services/dime/checkins.py's.
"""

import asyncio
from types import SimpleNamespace

import pytest

from schemas.flows import CHECKIN_RUN, CheckinAnswer, RunCheckin
from services.steps import checkin_flow
from services.clients import flows_client
from services.dime import checkins

pytestmark = [pytest.mark.unit]


@pytest.fixture
def flow(monkeypatch):
    s = SimpleNamespace(taken=True, sent=[], ran=[], ended=[], takes=0.0)

    async def send(command, key, message, *, idempotency_key):
        s.sent.append((command, key, message, idempotency_key))
        return s.taken

    async def run(checkin_id, reservation_id=None, *, retried=True):
        s.ran.append((checkin_id, reservation_id, retried))
        await asyncio.sleep(s.takes)
        s.ended.append(checkin_id)
        return CheckinAnswer(outcome="done")
    monkeypatch.setattr(flows_client, "send", send)
    monkeypatch.setattr(checkins, "run", run)
    return s


async def _hand_over():
    await checkin_flow.hand_over(7, 55)
    await asyncio.gather(*list(checkin_flow._RUNNING))


def test_a_claimed_one_is_handed_to_its_flow(flow):
    asyncio.run(_hand_over())
    assert flow.sent == [(CHECKIN_RUN, 7, RunCheckin(reservation_id=55), "checkin-7-run")]
    assert flow.ran == []


def test_with_no_restate_to_take_it_it_runs_here_and_nobody_runs_it_again(flow):
    flow.taken = False
    asyncio.run(_hand_over())
    assert flow.ran == [(7, 55, False)] and flow.ended == [7]


def test_a_caller_that_hangs_up_doesn_t_cut_it_off(flow):
    """The flows service restarting: its call comes again, and waits for the run that goes on."""
    flow.takes = 0.02

    async def go():
        call = asyncio.create_task(checkin_flow.run(7, RunCheckin(reservation_id=55)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert flow.ran == [(7, 55, True)] and flow.ended == []
        await asyncio.gather(*list(checkin_flow._RUNNING))
    asyncio.run(go())
    assert flow.ended == [7]
