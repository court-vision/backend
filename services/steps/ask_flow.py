"""
What the user asks Dime to do at a time, as a durable flow on Restate (Backboard row `restate-flows`):
the Ask object, keyed by the team, since a team's asks run one at a time.

    Dime     schedule_ask                        services/dime/asks.py checks what is asked
    backend  ->  Restate  Ask/{team}/take        `schedule` (or `cancel`)
    flows    ->  backend  /flows/asks/{team}/write       `write`: the row, under its id
    flows:   a timer for the team's next ask, held by Restate
    flows    ->  backend  /flows/asks/{team}/run         `run`, at that time: the asks that are due

An ask whose team has a check-in running waits for it. The check-in, an ask's own too, is a flow of its own
(services/steps/checkin_flow.py) that takes up to minutes, so its end is told rather than waited for: `freed` sends
Ask/{team}/look. The object's own timer stands at the check-in's stale time meanwhile, so a check-in that no
run brings to its end, or a word that was lost, costs minutes and never the ask.

An ask is saved once Restate has it (James, 2027-01-02, as for a pickup: see services/steps/pickup_flow.py): the flow
tries the write until the backend answers it. A cancel goes the same way, and closes the ask in the database directly
too when no answer comes within a moment: the object's timer then finds it closed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from cv_core.errors import NotFoundError
from cv_core.logging import get_logger
from schemas.flows import ASK_CALL_OFF, ASK_LOOK, ASK_TAKE, AskAnswer, AskOutcome, CancelAsk, Look, ScheduleAsk, TakeAsk
from services.clients import flows_client
from services.dime import asks

log = get_logger("ask_flow")


# ------------------------------- commands (the backend -> Restate) ------------------------------- #


async def schedule(team_id: int, req: TakeAsk) -> None:
    """Have a checked ask stored and run at its time. Raises FlowsUnavailable when Restate didn't take it, and NotFoundError
    when the team is gone."""
    sent = await flows_client.hand_over(ASK_TAKE, team_id, req, idempotency_key=f"ask-{req.ask_id}",
                                        step=lambda: write(team_id, req))
    if sent.answer is not None and sent.answer.outcome != "stored":
        raise NotFoundError("TEAM_NOT_FOUND", "That team isn't in Court Vision any more")


async def cancel(team_id: int, ask_id: int) -> bool:
    """Call a waiting ask off. False when it had already run or closed."""
    req = CancelAsk(ask_id=ask_id)
    try:
        got = (await flows_client.hand_over(ASK_CALL_OFF, team_id, req, step=lambda: cancel_step(team_id, req),
                                            idempotency_key=f"cancel-{ask_id}-{uuid.uuid4()}")).answer
    except flows_client.FlowsUnavailable:
        got = None
    if got is None:
        log.warning("ai_ask_cancel_unanswered", ask_id=ask_id, team_id=team_id)
        got = await cancel_step(team_id, req)
    return got.outcome == "cancelled"


async def freed(team_id: int, checkin_id: int) -> None:
    """The team's check-in has ended: the asks that fell due while it ran go now. Never raises."""
    try:
        now = datetime.now(timezone.utc)
        if any(asks._aware(row.due_at) <= now for row in await asks.waiting_of(team_id)):
            await flows_client.send(ASK_LOOK, team_id, Look(why=f"check-in {checkin_id} ended"),
                                    idempotency_key=f"ask-look-checkin-{checkin_id}")
    except Exception:
        log.exception("ai_ask_freed_failed", team_id=team_id, checkin_id=checkin_id)


# ------------------------------- steps (flows -> the backend) ------------------------------- #


async def _answer(outcome: AskOutcome, team_id: int) -> AskAnswer:
    return AskAnswer(outcome=outcome, due_at=await asks.next_look(team_id, datetime.now(timezone.utc)))


async def write(team_id: int, req: TakeAsk) -> AskAnswer:
    row = await asks.admit(team_id, req, datetime.now(timezone.utc))
    if row is None or row.team_id_id != team_id:
        log.error("ai_ask_not_stored", team_id=team_id, ask_id=req.ask_id, why="team_gone" if row is None else "id_taken")
        return await _answer("not_found", team_id)
    return await _answer("stored", team_id)


async def cancel_step(team_id: int, req: CancelAsk) -> AskAnswer:
    row = await asks.get(req.ask_id)
    if row is None or row.team_id_id != team_id:
        return await _answer("not_found", team_id)
    closed = await asks.close(req.ask_id, asks.CANCELLED, "user", datetime.now(timezone.utc))
    # Run again, the step finds the ask as it left it
    return await _answer("cancelled" if closed or row.state == asks.CANCELLED else "closed", team_id)


async def run(team_id: int) -> AskAnswer:
    await asks.run_team(team_id)
    return await _answer("looked", team_id)


async def store(team_id: int, req: ScheduleAsk) -> AskAnswer:
    """`write` as it was before TakeAsk, for what is on its way while that is deployed: its caller waited, and took an ask
    that wasn't stored by its `good_until` for one that never would be."""
    if datetime.now(timezone.utc) > req.good_until and await asks.get(req.ask_id) is None:
        return await _answer("late", team_id)
    return await write(team_id, req)
