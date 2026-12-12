"""
Clock jobs: what cron-runner calls on a clock ("One trigger runner: cron-runner", step 3).

Until step 3 cron-runner asked the data platform, whose routes looked for work and called the backend:
the scheduled pickups every minute (the data platform then emailed each outcome), Dime's asks every
minute and Dime's check-ins every quarter hour. The AI question log's retention sweep ran in a loop in
each API worker. Now cron-runner calls the backend straight, and the backend looks for work itself:

- `pickups` (POST /jobs/pickups/run, every minute): one query says whether a pickup or a stream lane
  decision is due. When one is, the run makes them (ScheduledPickupService.execute_due, which claims
  the rows with a lease) and each owner is emailed what became of theirs, as the data platform's
  scheduled_pickups pipeline did: a pickup that settled (executed, skipped, failed, expired) unless
  its lane is desk-only, and each lane notice unless the lane is desk-only. A deferred row waits
  silently. An email that fails costs that row its email, never the rest of the tick.
- Dime's asks and check-ins (POST /jobs/asks/run and /jobs/checkins/run) already look for work
  themselves (services/ai/asks.py, services/ai/checkins.py).
- The question retention sweep (POST /jobs/ai/questions/redact, daily): services/ai/questions.py.

A failure to make the run raises, so the route answers 500 and cron-runner reports the tick failed
(the data platform alerts on a streak of them); the next tick tries again.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from core.logging import get_logger
from db.base import db, run_db
from schemas.common import ApiStatus
from schemas.scheduled_pickup import PickupExecuteReq, PickupRunData, PickupRunResp
from services.event_jobs import recipient
from services.notification_service import NotificationService

log = get_logger("clock_jobs")

# Outcomes that end a row, and get an email. A deferred row waits silently.
SETTLED_OUTCOMES = frozenset({"executed", "skipped", "failed", "expired"})

# A pending pickup at or past its first attempt and its retry time, or an active stream lane whose
# next decision is due. Both read partial indexes; an idle minute costs this one query.
DUE_PICKUPS_SQL = (
    "SELECT EXISTS (SELECT 1 FROM usr.scheduled_pickups WHERE status = 'pending' "
    "AND not_before_at <= now() AND (next_attempt_at IS NULL OR next_attempt_at <= now())) "
    "OR EXISTS (SELECT 1 FROM usr.stream_lanes WHERE status = 'active' AND next_decision_at <= now())"
)


def pickups_due() -> bool:
    row = db.execute_sql(DUE_PICKUPS_SQL).fetchone()
    return bool(row and row[0])


def desk_only(lane: Any) -> bool:
    return lane is not None and getattr(lane, "notify", None) == "desk"


async def pickups(limit: int) -> PickupRunResp:
    """One tick of the scheduled-pickup executor, emails included."""
    from services.scheduled_pickup_service import ScheduledPickupService

    if not await run_db("clock_jobs.pickups_due", pickups_due):
        return PickupRunResp(status=ApiStatus.SUCCESS, message="No scheduled pickups are due",
                             data=PickupRunData(ran=False))
    run = await ScheduledPickupService.execute_due(PickupExecuteReq(limit=limit))
    data = run.data
    if data is None:  # execute_due always fills it; a failure raises
        raise RuntimeError(f"the pickups run answered without data: {run.message}")
    out = PickupRunData(ran=True, due=data.due, results=data.results, lanes=data.lanes)
    service = NotificationService()
    for result in data.results:
        if result.outcome in SETTLED_OUTCOMES and not desk_only(result.lane):
            await _email(out, "scheduled_pickup", result.team_id, result.user_id,
                         service.send_scheduled_pickup_result, result.model_dump(mode="json"),
                         pickup_id=result.pickup_id)
    for notice in data.lanes:
        if notice.notify != "desk":
            await _email(out, "stream_lane", notice.team_id, notice.user_id,
                         service.send_stream_lane_notice, notice.model_dump(mode="json"),
                         lane_id=notice.lane_id)
    log.info("scheduled_pickups_tick", due=out.due, results=len(out.results), lanes=len(out.lanes),
             emailed=out.emailed, email_failed=out.email_failed)
    return PickupRunResp(status=ApiStatus.SUCCESS, message=run.message, data=out)


async def _email(out: PickupRunData, what: str, team_id: int, user_id: int,
                 send: Callable[..., Any], body: dict[str, Any], **ids: Any) -> None:
    """Email one owner. Never raises: the pickup or the lane decision has happened whatever happens
    here, so an error costs this one its email, not the rest theirs. The recipient's queries run on a
    pooled connection (run_db); the send itself is an outside call, off the loop."""
    try:
        found = await run_db("clock_jobs.recipient", recipient, user_id, team_id)
        if found is None:
            log.warning(f"{what}_email_no_recipient", user_id=user_id, team_id=team_id, **ids)
            out.email_failed += 1
            return
        user, team, prefs = found
        sent = await asyncio.to_thread(send, user, team, body, prefs=prefs)
    except Exception as exc:  # the recipient's queries, or rendering the email
        log.warning(f"{what}_email_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}", **ids)
        out.email_failed += 1
        return
    if sent.success:
        out.emailed += 1
    else:
        log.warning(f"{what}_email_failed", team_id=team_id, error=sent.error, **ids)
        out.email_failed += 1
