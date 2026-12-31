"""
One of Dime's check-ins, as a durable flow on Restate (Backboard rows `restate-flows` and `deploy-any-hour`):
the Checkin object, keyed by the check-in's id, whose one step is the whole turn.

    backend  ->  Restate  Checkin/{id}/run           `hand_over`: a look at the team has claimed the check-in
    flows    ->  backend  /flows/checkins/{id}/run   `run`: the turn, answered once it has ended

A deploy lets the step finish (it is an open request, and a turn takes 10 to 80 seconds). When the backend
dies in the middle, the call breaks off and Restate asks again: the check-in is run a second time, and told
what the first one had done (services/dime/checkins.py `run`). When it is the flows service that dies, the turn
goes on here, and the call that comes again waits for its end.

With no Restate to hand it to (a development environment, or one that doesn't answer), it runs right here.
"""

from __future__ import annotations

import asyncio

from cv_core.logging import get_logger
from schemas.flows import CHECKIN_RUN, CheckinAnswer, RunCheckin
from services.clients import flows_client
from services.dime import checkins

log = get_logger("checkin_flow")

# The check-ins that run in this process, held so they aren't collected
_RUNNING: set[asyncio.Task[CheckinAnswer]] = set()


def _begin(checkin_id: int, req: RunCheckin, *, retried: bool) -> asyncio.Task[CheckinAnswer]:
    """The run in a task of its own: a caller that hangs up doesn't stop it."""
    task = asyncio.create_task(checkins.run(checkin_id, req.reservation_id, retried=retried))  # noqa: TID251 a step's caller may hang up. Restate asks again for a run that a deploy cut, unless it couldn't be reached and the run began here
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return task


async def hand_over(checkin_id: int, reservation_id: int) -> None:
    """Have a check-in that was just claimed run, with the budget put by for it. Never raises."""
    req = RunCheckin(reservation_id=reservation_id)
    if not await flows_client.send(CHECKIN_RUN, checkin_id, req, idempotency_key=f"checkin-{checkin_id}-run"):
        log.warning("checkin_run_here", checkin_id=checkin_id)
        _begin(checkin_id, req, retried=False)


async def run(checkin_id: int, req: RunCheckin) -> CheckinAnswer:
    """The step: the check-in, run to its end."""
    return await asyncio.shield(_begin(checkin_id, req, retried=True))
