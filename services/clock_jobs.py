"""
Clock jobs: what cron-runner calls on a clock ("One trigger runner: cron-runner", step 3).

Until step 3 cron-runner asked the data platform, whose routes looked for work and called the backend:
the scheduled pickups every minute (the data platform then emailed each outcome), Dime's asks every
minute and Dime's check-ins every quarter hour. The AI question log's retention sweep ran in a loop in
each API worker. Now cron-runner calls the backend straight, and the backend looks for work itself:

- `pickups` (POST /jobs/pickups/run): since step 4 not a clock at all. Each pending pickup and active
  stream lane holds its due time on the bus (migration 0069: pickup.due, lane.due), and cron-runner
  calls this at that time with the events, so the run makes the rows and lane decisions named
  (ScheduledPickupService.execute_due, which claims them with a lease) and knows nothing about
  schedules. A hand call with no body looks for due rows itself: one query says whether any is due,
  and it ends there when none is. Either way each owner is emailed what became of theirs, as the
  data platform's scheduled_pickups pipeline did: a pickup that settled (executed, skipped, failed,
  expired) unless its lane is desk-only, and each lane notice unless the lane is desk-only. A
  deferred row waits silently (its new time is its next event). An email that fails costs that row
  its email, never the rest of the run.
- Dime's asks and check-ins (POST /jobs/asks/run and /jobs/checkins/run): since step 4 not clocks
  either (migration 0070). A waiting ask holds its time on the bus (ask.due {asks}), a switched-on
  team its next look at the schedule (checkin.due {teams}), a running check-in the time it counts as
  dead (checkin.stale {checkins}); cron-runner calls with the events at those times, and a change to
  the schedule (schedule.changed) looks at every team. A hand call with no body looks for due asks,
  or at every team, itself (services/ai/asks.py, services/ai/checkins.py).
- The question retention sweep (POST /jobs/ai/questions/redact, daily): services/ai/questions.py.

A failure to make the run raises, so the route answers 500 and cron-runner reports the run failed
(the data platform alerts on a streak of them) and sends its events again.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from core.errors import BadRequestError
from core.logging import get_logger
from db.base import db, run_db
from schemas.autopilot import (AskRunData, AskRunResp, AskStarted, CheckinRunData, CheckinRunResp,
                               CheckinStarted)
from schemas.common import ApiStatus
from schemas.events import EventsReq
from schemas.scheduled_pickup import MAX_NAMED, PickupExecuteReq, PickupResult, PickupRunData, PickupRunResp
from services.event_jobs import recipient
from services.notification_service import NotificationService

log = get_logger("clock_jobs")

# Outcomes that end a row, and get an email. A deferred row waits silently.
SETTLED_OUTCOMES = frozenset({"executed", "skipped", "failed", "expired"})

# The due events' kinds, and the key each names its rows by (migrations 0069 and 0070).
PICKUP_DUE, LANE_DUE = "pickup.due", "lane.due"
ASK_DUE, CHECKIN_DUE, CHECKIN_STALE = "ask.due", "checkin.due", "checkin.stale"
# Every team's next look is written again when the schedule changes (migration 0066)
SCHEDULE_CHANGED = "schedule.changed"

# A hand call's check: a pending pickup at or past its first attempt and its retry time, or an active
# stream lane whose next decision is due. Both read partial indexes. A pickup the flows service times
# (timed_by restate, migration 0077) is its Pickup object's to try, never this run's.
DUE_PICKUPS_SQL = (
    "SELECT EXISTS (SELECT 1 FROM usr.scheduled_pickups WHERE status = 'pending' AND timed_by = 'events' "
    "AND not_before_at <= now() AND (next_attempt_at IS NULL OR next_attempt_at <= now())) "
    "OR EXISTS (SELECT 1 FROM usr.stream_lanes WHERE status = 'active' AND next_decision_at <= now())"
)


def pickups_due() -> bool:
    row = db.execute_sql(DUE_PICKUPS_SQL).fetchone()
    return bool(row and row[0])


def desk_only(lane: Any) -> bool:
    return lane is not None and getattr(lane, "notify", None) == "desk"


def named_ids(req: EventsReq, kind: str, key: str) -> list[int]:
    """The row ids the events of `kind` name under `key`, in order, once each. A key that is not a
    list of ids names nothing (an event of another shape is left alone)."""
    out: dict[int, None] = {}
    for event in req.events:
        if event.kind != kind:
            continue
        ids = event.keys.get(key)
        if not isinstance(ids, list):
            continue
        for i in ids:
            if isinstance(i, int) and not isinstance(i, bool) and i > 0:
                out[i] = None
    return list(out)


async def pickups(limit: int, req: Optional[EventsReq] = None) -> PickupRunResp:
    """One run of the scheduled-pickup executor, emails included: the rows and lanes the due events
    name, or with no events (a hand call) every due one, up to `limit` of each."""
    from services.scheduled_pickup_service import ScheduledPickupService

    if req is not None:
        pickup_ids = named_ids(req, PICKUP_DUE, "pickups")
        lane_ids = named_ids(req, LANE_DUE, "lanes")
        if not pickup_ids and not lane_ids:
            return PickupRunResp(status=ApiStatus.SUCCESS, message="The events name no pickup or lane",
                                 data=PickupRunData(ran=False, events=len(req.events)))
        if len(pickup_ids) > MAX_NAMED or len(lane_ids) > MAX_NAMED:
            # cron-runner sends four events a call, each naming one row; a body naming more is refused
            # here rather than failing inside the run.
            raise BadRequestError("PICKUP_EVENTS_TOO_MANY",
                                  f"A run takes at most {MAX_NAMED} pickups and {MAX_NAMED} lanes; the events "
                                  f"name {len(pickup_ids)} and {len(lane_ids)}")
        ask = PickupExecuteReq(limit=limit, pickup_ids=pickup_ids, lane_ids=lane_ids)
    elif not await run_db("clock_jobs.pickups_due", pickups_due):
        return PickupRunResp(status=ApiStatus.SUCCESS, message="No scheduled pickups are due",
                             data=PickupRunData(ran=False))
    else:
        ask = PickupExecuteReq(limit=limit)
    run = await ScheduledPickupService.execute_due(ask)
    data = run.data
    if data is None:  # execute_due always fills it; a failure raises
        raise RuntimeError(f"the pickups run answered without data: {run.message}")
    out = PickupRunData(ran=True, events=len(req.events) if req is not None else 0, due=data.due,
                        results=data.results, lanes=data.lanes, requeued=data.requeued)
    service = NotificationService()
    await email_settled(out, data.results, service)
    for notice in data.lanes:
        if notice.notify != "desk":
            await _email(out, "stream_lane", notice.team_id, notice.user_id,
                         service.send_stream_lane_notice, notice.model_dump(mode="json"),
                         lane_id=notice.lane_id)
    log.info("scheduled_pickups_tick", events=out.events, due=out.due, results=len(out.results),
             lanes=len(out.lanes), requeued=out.requeued, emailed=out.emailed, email_failed=out.email_failed)
    return PickupRunResp(status=ApiStatus.SUCCESS, message=run.message, data=out)


async def email_settled(out: PickupRunData, results: list[PickupResult],
                        service: Optional[NotificationService] = None) -> None:
    """Email each owner what became of their pickup: one that settled (executed, skipped, failed,
    expired), unless its lane is desk-only. A deferred one waits silently. Also the Pickup flow's
    attempt (services/pickup_flow.py), so an owner hears the same whichever times the pickup."""
    service = service or NotificationService()
    for result in results:
        if result.outcome in SETTLED_OUTCOMES and not desk_only(result.lane):
            await _email(out, "scheduled_pickup", result.team_id, result.user_id,
                         service.send_scheduled_pickup_result, result.model_dump(mode="json"),
                         pickup_id=result.pickup_id)


async def checkins(req: Optional[EventsReq] = None) -> CheckinRunResp:
    """One look at Dime's check-in schedule: the teams the checkin.due events name, the check-ins the
    checkin.stale events name, or every switched-on team when the schedule changed or with no events
    (a hand call)."""
    from services.ai import checkins as dime_checkins

    if req is None:
        out = await dime_checkins.run_due()
    else:
        team_ids = named_ids(req, CHECKIN_DUE, "teams")
        checkin_ids = named_ids(req, CHECKIN_STALE, "checkins")
        if any(e.kind == SCHEDULE_CHANGED for e in req.events):
            out = await dime_checkins.run_due(checkin_ids=checkin_ids, answering=team_ids)
        elif team_ids or checkin_ids:
            out = await dime_checkins.run_due(team_ids=team_ids, checkin_ids=checkin_ids)
        else:
            return CheckinRunResp(status=ApiStatus.SUCCESS, message="The events name no team or check-in",
                                  data=CheckinRunData(off=False, teams=0, started=[], missed=0, skipped=0, stale=0,
                                                      events=len(req.events)))
    started = [CheckinStarted(checkin_id=s.checkin_id, team_id=s.team_id, kind=s.kind, date=s.nba_date)
               for s in out["started"]]
    return CheckinRunResp(
        status=ApiStatus.SUCCESS,
        message="Check-ins are off" if out["off"] else f"Started {len(started)} check-in(s)",
        data=CheckinRunData(off=out["off"], teams=out["teams"], started=started, missed=out["missed"],
                            skipped=out["skipped"], stale=out["stale"], requeued=out["requeued"],
                            events=len(req.events) if req is not None else 0),
    )


async def asks(req: Optional[EventsReq] = None) -> AskRunResp:
    """Dime's asks that fell due: the ones the ask.due events name, or with no events (a hand call)
    every due one."""
    from services.ai import asks as dime_asks

    ask_ids = named_ids(req, ASK_DUE, "asks") if req is not None else None
    if ask_ids is not None and not ask_ids:
        return AskRunResp(status=ApiStatus.SUCCESS, message="The events name no ask",
                          data=AskRunData(off=False, started=[], waiting=0, closed=0, stale=0,
                                          events=len(req.events) if req is not None else 0))
    out = await dime_asks.run_due(ask_ids=ask_ids)
    return AskRunResp(
        status=ApiStatus.SUCCESS,
        message="Check-ins are off" if out["off"] else f"Started {len(out['started'])} ask(s)",
        data=AskRunData(off=out["off"], started=[AskStarted(**s) for s in out["started"]], waiting=out["waiting"],
                        closed=out["closed"], stale=out["stale"], requeued=out["requeued"],
                        events=len(req.events) if req is not None else 0),
    )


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
    if sent.muted:
        return  # the owner picked Off for this kind of alert: nothing was sent, and nothing failed
    if sent.success:
        out.emailed += 1
    else:
        log.warning(f"{what}_email_failed", team_id=team_id, error=sent.error, **ids)
        out.email_failed += 1
