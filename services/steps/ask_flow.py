"""
What the user asks Dime to do at a time, as a durable flow on Restate (Backboard row `restate-flows`):
the Ask object, keyed by the team, since a team's asks run one at a time.

    Dime     schedule_ask                        services/dime/asks.py checks what is asked
    backend  ->  Restate  Ask/{team}/schedule    `schedule` (or `cancel`)
    flows    ->  backend  /flows/asks/{team}/store       `store`: the row, under its id
    flows:   a timer for the team's next ask, held by Restate
    flows    ->  backend  /flows/asks/{team}/run         `run`, at that time: the asks that are due

An ask whose team has a check-in running waits for it. The check-in, an ask's own too, is a flow of its own
(services/steps/checkin_flow.py) that takes up to minutes, so its end is told rather than waited for: `freed` sends
Ask/{team}/look. The object's own timer stands at the check-in's stale time meanwhile, so a check-in that no
run brings to its end, or a word that was lost, costs minutes and never the ask.

A command whose answer never comes back: `schedule` waits out its `good_until`, and then the database says
whether the ask got in; `cancel` closes the ask in the database directly, and the object's timer finds it
closed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from cv_core.logging import get_logger
from db.models.autopilot import AiAsk
from schemas.flows import ASK_CANCEL, ASK_LOOK, ASK_SCHEDULE, AskAnswer, AskOutcome, CancelAsk, Look, ScheduleAsk
from services.clients import flows_client
from services.dime import asks

log = get_logger("ask_flow")


# ------------------------------- commands (the backend -> Restate) ------------------------------- #


async def schedule(req: ScheduleAsk) -> Optional[AiAsk]:
    """Store a checked ask through the Ask object, and return it; None when the team has as many waiting
    as it may. Raises FlowsUnavailable when no answer came and the ask isn't stored (it never will be)."""
    try:
        got = await flows_client.run(ASK_SCHEDULE, req.team_id, req, step=lambda: store(req.team_id, req),
                                     idempotency_key=f"ask-{req.ask_id}-schedule")
        if got.outcome == "limit":
            return None
        if got.outcome != "stored":
            raise flows_client.FlowsUnavailable()
    except flows_client.FlowsUnavailable as exc:
        if not exc.maybe_taken:
            raise
        await flows_client.wait_out(req.good_until)
        row = await asks.get(req.ask_id)
        log.warning("ai_ask_schedule_unanswered", ask_id=req.ask_id, team_id=req.team_id, kept=row is not None)
        if row is None:
            raise
        return row
    return await asks.get(req.ask_id)


async def cancel(team_id: int, ask_id: int) -> bool:
    """Call a waiting ask off. False when it had already run or closed."""
    try:
        got = await flows_client.run(ASK_CANCEL, team_id, CancelAsk(ask_id=ask_id),
                                     step=lambda: cancel_step(team_id, CancelAsk(ask_id=ask_id)),
                                     idempotency_key=f"ask-{ask_id}-cancel-{uuid.uuid4()}")
    except flows_client.FlowsUnavailable:
        log.warning("ai_ask_cancel_unanswered", ask_id=ask_id, team_id=team_id)
        got = await cancel_step(team_id, CancelAsk(ask_id=ask_id))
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


async def store(team_id: int, req: ScheduleAsk) -> AskAnswer:
    now = datetime.now(timezone.utc)
    if req.team_id != team_id:
        return await _answer("not_found", team_id)
    if now > req.good_until and await asks.get(req.ask_id) is None:
        return await _answer("late", team_id)
    try:
        row = await asks.admit(req.ask_id, req.user_id, team_id, req.conversation_id, req.what, req.due_at, now,
                               req.good_until)
    except flows_client.TooLate:
        return await _answer("late", team_id)
    return await _answer("stored" if row is not None else "limit", team_id)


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
