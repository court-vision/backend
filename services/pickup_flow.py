"""
A scheduled pickup as a durable flow on Restate (Backboard row `restate-flows`, step 1: the pilot).

On a pilot team (services/flows_client.py) a pickup is a command, not a row with a due event:

    the desk     POST /teams/{id}/pickups        ScheduledPickupService.schedule checks it, as for any team
    backend  ->  Restate  Pickup/{id}/schedule   `schedule` here: an id from the sequence, then the call
    flows    ->  backend  /flows/pickups/{id}/write      `write`: the row, timed_by restate (an upsert by id)
    flows:   a timer for the row's first attempt, held by Restate
    flows    ->  backend  /flows/pickups/{id}/attempt    `attempt`, at that time: the executor's own attempt
    flows:   a timer for the next attempt while the row is pending, or done

A cancel is a command too (`cancel` -> Pickup/{id}/cancel -> `cancel_step`), so the object drops its
timer and nothing fires for a cancelled pickup. The row records no due event (migration 0077) and
the executor's runs leave it alone: the Pickup object is the only thing that says when it is tried.

The step routes are safe to call twice, which is what lets Restate rerun a step after a crash:
`write` returns the stored row for an id it already has, `cancel_step` says a cancelled row is no
longer pending, and `attempt` claims the row as the executor does (bumping `attempts` fences it), so
a rerun finds it settled, or held by the attempt that is still running, and says so.

A command whose answer never comes back (Restate unreachable, or still retrying the write when the
wait runs out) is settled here, in one statement: the row stays if the write got in, and otherwise
a cancelled row takes its id, so a write that lands later finds it and times nothing (`_settle`).
The desk's answer and what the Pickup object does then always agree.

The step routes take the pipeline token. They only touch the pilot's rows: `write` refuses a team
outside the pilot and an id stored for anyone else, and `cancel_step` only cancels rows the Pickup
object times.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from peewee import IntegrityError

from core.errors import AuthorizationError
from core.logging import get_logger
from core.settings import settings
from db.base import db, run_db
from schemas.scheduled_pickup import (
    PickupFlowWriteReq,
    PickupResult,
    PickupRunData,
    PickupStepAnswer,
    PickupStepError,
    ScheduledPickup,
)
from services import flows_client
from services.scheduled_pickup_service import (
    CANCELLED,
    IN_PROGRESS,
    PENDING,
    RESTATE,
    RETRY,
    ScheduledPickupDuplicate,
    ScheduledPickupService,
    _cancel_pickup,
    _claim_due,
    _model,
    _timed_by,
    to_schema,
)

log = get_logger("pickup_flow")

OBJECT = "Pickup"


# ------------------------------- DB ------------------------------- #


def _next_id() -> int:
    """The id the pickup will have, taken before anything is written: the flow's key, and what makes
    its write an upsert."""
    return int(db.execute_sql("SELECT nextval(pg_get_serial_sequence('usr.scheduled_pickups', 'id'))").fetchone()[0])


def _get(pickup_id: int):
    Row = _model()
    return Row.get_or_none(Row.id == pickup_id)


def _fields(pickup_id: int, req: PickupFlowWriteReq, now: datetime) -> dict[str, Any]:
    return dict(
        id=pickup_id, user=req.user_id, team=req.team_id, add_player_id=req.add_player_id,
        drop_player_id=req.drop_player_id, add_name=req.add_name, add_team=req.add_team,
        drop_name=req.drop_name, drop_team=req.drop_team, scoring_period_id=req.scoring_period_id,
        nba_date=req.nba_date, not_before_at=req.not_before_at, deadline_at=req.deadline_at,
        status=PENDING, created_at=now, updated_at=now, made_by_autopilot=req.made_by_autopilot,
        timed_by=RESTATE,
    )


def _same(row: Any, req: PickupFlowWriteReq) -> bool:
    """Whether a stored row is this command's: a rerun of the write, or the cancelled row `_settle`
    left for it, never another team's or user's pickup under the same id."""
    return (row.team_id == req.team_id and row.user_id == req.user_id and row.add_player_id == req.add_player_id
            and row.timed_by == RESTATE)


def _store(pickup_id: int, req: PickupFlowWriteReq, now: datetime):
    """The row under `pickup_id`: the one already stored (a rerun of the step, or `_settle`'s
    cancelled row), or a new one. Raises ScheduledPickupDuplicate when that player already has a
    pending pickup on the team."""
    Row = _model()
    found = Row.get_or_none(Row.id == pickup_id)
    if found is not None:
        return found
    try:
        with db.atomic():
            return Row.create(**_fields(pickup_id, req, now))
    except IntegrityError as exc:
        found = Row.get_or_none(Row.id == pickup_id)    # the same step run twice at once, or `_settle`
        if found is not None:
            return found
        raise ScheduledPickupDuplicate() from exc


def _settle(pickup_id: int, req: PickupFlowWriteReq, now: datetime):
    """Decide a command whose answer was lost: the row the write stored, if it got in, and
    otherwise a cancelled row under its id (reason flows_unavailable), which a later write finds and
    keeps. One INSERT .. ON CONFLICT DO NOTHING, so the write and this can't both win."""
    Row = _model()
    Row.insert(**{**_fields(pickup_id, req, now), "status": CANCELLED, "reason": "flows_unavailable"}) \
        .on_conflict_ignore().execute()
    return Row.get_by_id(pickup_id)


def _hold_back(pickup_id: int, now: datetime, until: datetime) -> int:
    """Roster writes are off: a due row waits RETRY without an attempt counted, as the executor's
    runs push theirs back."""
    Row = _model()
    due = ((Row.id == pickup_id) & (Row.status == PENDING) & (Row.timed_by == RESTATE) & (Row.not_before_at <= now)
           & (Row.next_attempt_at.is_null(True) | (Row.next_attempt_at <= now)))
    return Row.update(next_attempt_at=until, reason="writes_disabled", updated_at=now).where(due).execute()


# ------------------------------- answers ------------------------------- #


def due_at(row: Any) -> Optional[datetime]:
    """When a pending row's next attempt is due: the later of its first attempt and its retry (or
    the lease of the attempt running now). None once it has ended."""
    if row.status != PENDING:
        return None
    return max(row.not_before_at, row.next_attempt_at or row.not_before_at)


def answer(outcome: str, row: Any = None, error: Optional[PickupStepError] = None) -> PickupStepAnswer:
    return PickupStepAnswer(outcome=outcome, pickup=to_schema(row) if row is not None else None,
                            due_at=due_at(row) if row is not None else None, error=error)


# ------------------------------- commands (the desk -> Restate) ------------------------------- #


async def schedule(req: PickupFlowWriteReq) -> ScheduledPickup:
    """Store a checked pickup through the Pickup object and return the stored row. Raises
    ScheduledPickupDuplicate as the insert would, and FlowsUnavailable when the answer never came and
    the pickup isn't stored (it never will be: `_settle`)."""
    pickup_id = await run_db("pickup_flow.next_id", _next_id)
    try:
        got = PickupStepAnswer.model_validate(await flows_client.call(
            OBJECT, pickup_id, "schedule", req.model_dump(mode="json"),
            idempotency_key=f"pickup-{pickup_id}-schedule"))
    except flows_client.FlowsUnavailable:
        row = await run_db("pickup_flow.settle", _settle, pickup_id, req, datetime.now(timezone.utc))
        if row.status != PENDING:
            log.warning("scheduled_pickup_unanswered", pickup_id=pickup_id, team_id=req.team_id, kept=False)
            raise
        # The write got in, so the Pickup object goes on to time it (Restate keeps running the command).
        log.warning("scheduled_pickup_unanswered", pickup_id=pickup_id, team_id=req.team_id, kept=True)
        return to_schema(row)
    if got.outcome == "duplicate":
        raise ScheduledPickupDuplicate()
    if got.outcome != "stored" or got.pickup is None:
        raise RuntimeError(f"Pickup/{pickup_id}/schedule answered {got.outcome}")
    return got.pickup


async def cancel(team_id: int, pickup_id: int) -> PickupStepAnswer:
    """Cancel through the Pickup object, which drops its timer once the row is cancelled."""
    return PickupStepAnswer.model_validate(await flows_client.call(
        OBJECT, pickup_id, "cancel", {"team_id": team_id}, idempotency_key=f"pickup-{pickup_id}-cancel-{uuid.uuid4()}"))


# ------------------------------- steps (flows -> the backend) ------------------------------- #


async def write(pickup_id: int, req: PickupFlowWriteReq) -> PickupStepAnswer:
    if req.team_id not in flows_client.PILOT_TEAM_IDS:
        raise AuthorizationError("NOT_IN_FLOWS", "This team's pickups aren't timed by the flows service")
    now = datetime.now(timezone.utc)
    try:
        row = await run_db("pickup_flow.write", _store, pickup_id, req, now)
    except ScheduledPickupDuplicate as exc:
        return answer("duplicate", error=PickupStepError(error_code=exc.error_code, message=exc.message))
    if not _same(row, req):
        log.error("scheduled_pickup_id_taken", pickup_id=pickup_id, team_id=req.team_id)
        return answer("conflict", error=PickupStepError(error_code="SCHEDULED_PICKUP_ID_TAKEN",
                                                        message="That id is another pickup's"))
    log.info("scheduled_pickup_stored", pickup_id=pickup_id, team_id=row.team_id, add=row.add_player_id,
             drop=row.drop_player_id, day=row.scoring_period_id, not_before_at=row.not_before_at.isoformat(),
             timed_by=row.timed_by)
    return answer("stored", row)


async def cancel_step(pickup_id: int, team_id: int) -> PickupStepAnswer:
    if await run_db("pickup_flow.timed_by", _timed_by, team_id, pickup_id) != RESTATE:
        return answer("not_found")   # not this team's, or not a row the Pickup object times
    found = await run_db("pickup_flow.cancel", _cancel_pickup, team_id, pickup_id, datetime.now(timezone.utc))
    if found is None:
        return answer("not_found")
    prior, row = found
    if prior == PENDING:
        log.info("scheduled_pickup_cancelled", team_id=team_id, pickup_id=pickup_id, timed_by=RESTATE)
        return answer("cancelled", row)
    return answer("in_progress" if prior == IN_PROGRESS else "not_pending", row)


async def attempt(pickup_id: int) -> PickupStepAnswer:
    """One attempt at the row, made as the executor makes one (ScheduledPickupService.attempt_claimed),
    and the owner emailed when it settles. `waiting` when it isn't due yet or another attempt holds it,
    `settled` when it had already ended (a rerun of this step finds it so)."""
    from services.clock_jobs import email_settled

    now = datetime.now(timezone.utc)
    if not settings.roster_writes_enabled:
        await run_db("pickup_flow.hold_back", _hold_back, pickup_id, now, now + RETRY)
        rows = []
    else:
        rows = await run_db("pickup_flow.claim", _claim_due, now, None, [pickup_id], (), RESTATE)
    results: list[PickupResult] = []
    for row in rows:
        result = await ScheduledPickupService.attempt_claimed(row, now)
        if result is not None:
            results.append(result)
    if results:
        await email_settled(PickupRunData(ran=True, due=len(rows), results=results), results)
    row = await run_db("pickup_flow.get", _get, pickup_id)
    if row is None:
        return answer("not_found")
    if rows:
        return answer("attempted", row)
    return answer("waiting" if row.status == PENDING else "settled", row)
