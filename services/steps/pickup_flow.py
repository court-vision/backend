"""
A scheduled pickup as a durable flow on Restate (Backboard row `restate-flows`).

A pickup is a command: nothing scans for due rows, and nothing on a clock or an event bus tries one.

    the desk     POST /teams/{id}/pickups        ScheduledPickupService.schedule checks it
    backend  ->  Restate  Pickup/{id}/schedule   `schedule` here: an id from the sequence, then the call
    flows    ->  backend  /flows/pickups/{id}/write      `write`: the row (an upsert by id)
    flows:   a timer for the row's first attempt, held by Restate
    flows    ->  backend  /flows/pickups/{id}/attempt    `attempt`, at that time
    flows:   a timer for the next attempt while the row is pending, or done

The commands, the steps' messages and what each means are in schemas/flows.py; the flows service's
types are generated from there (api/contract.py). A pickup a stream lane schedules is stored by the
lane's own step (services/steps/lane_flow.py), and the lane's flow tells the Pickup object when it is due.

A cancel is a command too (`cancel` -> Pickup/{id}/cancel -> `cancel_step`), so the object drops its
timer and nothing fires for a cancelled pickup. The object runs one handler at a time, so a cancel
that has a waiver claim to take back never meets an attempt that asks how the claim ended.

The step routes are safe to call twice, which is what lets Restate rerun a step after a crash:
`write` returns the stored row for an id it already has, `cancel_step` says a cancelled row is no
longer pending, and `attempt` claims the row (bumping `attempts` fences it), so a rerun finds it
settled, or held by the attempt that is still running, and says so.

A command whose answer never comes back (Restate unreachable, or still retrying the write when the
wait runs out) is settled here, in one statement: the row stays if the write got in, and otherwise
a cancelled row takes its id, so a write that lands later finds it and times nothing (`_settle`).
The desk's answer and what the Pickup object does then always agree. The settle runs in a task of
its own, so a caller cancelled meanwhile can't skip it, and the desk gets the row back only when it
is this command's. A cancel Restate doesn't answer cancels the row here (`cancel_step`): the
object's timer then finds it ended.

The step routes take the pipeline token. `write` stores only under an id the sequence has handed out
(it never takes one a later insert needs), never for an id stored for anyone else, and never a drop
of a player an active stream lane holds (the desk checked that first; the write checks again).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from peewee import IntegrityError
from pydantic import ValidationError

from cv_core.logging import get_logger
from core.settings import settings
from db.base import db, run_db
from schemas.flows import (
    PICKUP_CANCEL,
    PICKUP_SCHEDULE,
    CancelPickup,
    Command,
    PickupAnswer,
    PickupOutcome,
    PickupRefusal,
    SchedulePickup,
)
from schemas.scheduled_pickup import ScheduledPickup
from services.moves import flow_emails
from services.clients import flows_client
from services.moves.scheduled_pickup_service import (
    CANCELLED,
    IN_PROGRESS,
    PENDING,
    RETRY,
    ScheduledPickupDuplicate,
    ScheduledPickupInvalid,
    ScheduledPickupService,
    _cancel_pickup,
    _claim_due,
    _due_clause,
    _hold_claim,
    _invalid,
    _lane_holders,
    _model,
    to_schema,
)

log = get_logger("pickup_flow")

TEAM_BUSY = timedelta(seconds=5)     # another of the team's pickups is being attempted: this one looks again then

# What the cancel step answers (`cancel_step`), so what the cancel command can.
CANCEL_OUTCOMES: tuple[PickupOutcome, ...] = ("cancelled", "not_pending", "in_progress", "not_found", "claim_kept")


# ------------------------------- DB ------------------------------- #


def _next_id() -> int:
    """The id the pickup will have, taken before anything is written: the flow's key, and what makes
    its write an upsert."""
    return int(db.execute_sql("SELECT nextval(pg_get_serial_sequence('usr.scheduled_pickups', 'id'))").fetchone()[0])


def _handed_out(pickup_id: int) -> bool:
    """Whether the table's sequence has given out `pickup_id` (`_next_id`), so storing it can never
    take an id a later insert will be given."""
    last = db.execute_sql(
        "SELECT pg_sequence_last_value(pg_get_serial_sequence('usr.scheduled_pickups', 'id')::regclass)").fetchone()[0]
    return last is not None and 0 < pickup_id <= int(last)


def _get(pickup_id: int):
    Row = _model()
    return Row.get_or_none(Row.id == pickup_id)


def _fields(pickup_id: int, req: SchedulePickup, now: datetime) -> dict[str, Any]:
    return dict(
        id=pickup_id, user=req.user_id, team=req.team_id, add_player_id=req.add_player_id,
        drop_player_id=req.drop_player_id, add_name=req.add_name, add_team=req.add_team,
        drop_name=req.drop_name, drop_team=req.drop_team, scoring_period_id=req.scoring_period_id,
        nba_date=req.nba_date, not_before_at=req.not_before_at, deadline_at=req.deadline_at,
        status=PENDING, created_at=now, updated_at=now, made_by_autopilot=req.made_by_autopilot,
        start_over_idle=req.start_over_idle, claim_on_waivers=req.claim_on_waivers,
    )


def _same(row: Any, req: SchedulePickup) -> bool:
    """Whether a stored row is this command's: a rerun of the write, or the cancelled row `_settle`
    left for it, never another pickup under the same id (another team's or user's, other players,
    another day, or one Dime made where the owner didn't)."""
    return (row.team_id == req.team_id and row.user_id == req.user_id and row.add_player_id == req.add_player_id
            and row.drop_player_id == req.drop_player_id and row.scoring_period_id == req.scoring_period_id
            and bool(row.made_by_autopilot) == req.made_by_autopilot)


def _store(pickup_id: int, req: SchedulePickup, now: datetime):
    """The row under `pickup_id`: the one already stored (a rerun of the step, or `_settle`'s
    cancelled row), or a new one. Raises ScheduledPickupDuplicate when that player already has a
    pending pickup on the team, and ScheduledPickupInvalid when the drop is a player an active stream
    lane holds (as the desk checks before the command)."""
    Row = _model()
    found = Row.get_or_none(Row.id == pickup_id)
    if found is not None:
        return found
    if req.drop_player_id is not None and req.drop_player_id in _lane_holders(req.team_id):
        raise _invalid("drop_is_lane_holder", "A stream lane holds its spot with that player — stop the lane to "
                                              "drop them", req.drop_player_id)
    try:
        with db.atomic():
            return Row.create(**_fields(pickup_id, req, now))
    except IntegrityError as exc:
        found = Row.get_or_none(Row.id == pickup_id)    # the same step run twice at once, or `_settle`
        if found is not None:
            return found
        raise ScheduledPickupDuplicate() from exc


def _tombstone(row: Any) -> bool:
    """Whether `row` is `_settle`'s cancelled row: the command's write never got in."""
    return row.status == CANCELLED and row.reason == "flows_unavailable"


def _kept(row: Any, req: SchedulePickup) -> bool:
    """Whether the row `_settle` found is this command's pickup, stored: not its cancelled row, and
    not another pickup that took its id."""
    return _same(row, req) and not _tombstone(row)


def _settle(pickup_id: int, req: SchedulePickup, now: datetime):
    """Decide a command whose answer was lost: the row the write stored, if it got in, and
    otherwise a cancelled row under its id (reason flows_unavailable), which a later write finds and
    keeps. One INSERT .. ON CONFLICT DO NOTHING, so the write and this can't both win."""
    Row = _model()
    Row.insert(**{**_fields(pickup_id, req, now), "status": CANCELLED, "reason": "flows_unavailable"}) \
        .on_conflict_ignore().execute()
    return Row.get_by_id(pickup_id)


_settling: set[asyncio.Task] = set()


def _settle_soon(pickup_id: int, req: SchedulePickup, why: str) -> asyncio.Task:
    """`_settle` in a task of its own, so a caller cancelled while it waits for the database (a
    check-in's deadline) leaves it running: a lost answer is always settled. The task logs what it
    found, since its caller may be gone by then."""
    task = asyncio.ensure_future(run_db("pickup_flow.settle", _settle, pickup_id, req, datetime.now(timezone.utc)))  # noqa: TID251 a lost answer is settled though its caller has gone
    _settling.add(task)

    def done(t: asyncio.Task) -> None:
        _settling.discard(t)
        if t.cancelled() or t.exception() is not None:
            log.error("scheduled_pickup_settle_failed", pickup_id=pickup_id, team_id=req.team_id, why=why,
                      error=None if t.cancelled() else repr(t.exception()))
            return
        row = t.result()
        if not _same(row, req):
            log.error("scheduled_pickup_id_taken", pickup_id=pickup_id, team_id=req.team_id, why=why)
        log.warning(f"scheduled_pickup_{why}", pickup_id=pickup_id, team_id=req.team_id, kept=_kept(row, req),
                    status=row.status)
    task.add_done_callback(done)
    return task


def _hold_back(pickup_id: int, now: datetime, until: datetime) -> int:
    """Roster writes are off: a due row waits without an attempt counted."""
    Row = _model()
    return (Row.update(next_attempt_at=until, reason="writes_disabled", updated_at=now)
            .where((Row.id == pickup_id) & _due_clause(Row, now)).execute())


# ------------------------------- answers ------------------------------- #


def due_at(row: Any) -> Optional[datetime]:
    """When a pending row's next attempt is due: the later of its first attempt and its retry (or
    the lease of the attempt running now). None once it has ended."""
    if row.status != PENDING:
        return None
    return max(row.not_before_at, row.next_attempt_at or row.not_before_at)


def answer(outcome: PickupOutcome, row: Any = None, error: Optional[PickupRefusal] = None,
           not_before: Optional[datetime] = None) -> PickupAnswer:
    """The row goes as the desk shows it: the flow passes it on unread, and `_row` reads it back.
    `not_before`: a pending row isn't due sooner than this."""
    due = due_at(row) if row is not None else None
    if due is not None and not_before is not None:
        due = max(due, not_before)
    return PickupAnswer(outcome=outcome, pickup=to_schema(row).model_dump(mode="json") if row is not None else None,
                        due_at=due, error=error)


def _row(got: PickupAnswer) -> Optional[ScheduledPickup]:
    return ScheduledPickup.model_validate(got.pickup) if got.pickup is not None else None


# ------------------------------- commands (the desk -> Restate) ------------------------------- #


def _read(command: Command, pickup_id: int, got: PickupAnswer, *outcomes: str) -> Optional[ScheduledPickup]:
    """The row an answer carries (only not_found has none), when the answer is one of `outcomes`. The
    flow passes the row on unread, so an answer can be a PickupAnswer and still say nothing the desk
    can use. That counts as an answer that never came (FlowsUnavailable), for the caller to settle."""
    why = "no such answer, or no pickup in it"
    try:
        row = _row(got)
    except ValidationError as exc:
        row, why = None, f"not a pickup: {exc.errors(include_url=False)}"[:600]
    if got.outcome in outcomes and (row is not None or got.outcome == "not_found"):
        return row
    log.error("flows_answer_unusable", pickup_id=pickup_id, handler=command.handler, outcome=got.outcome, error=why)
    raise flows_client.FlowsUnavailable(data={"handler": f"{command.object}.{command.handler}"})


async def schedule(req: SchedulePickup, before_send: Optional[Callable[[int], Awaitable[None]]] = None
                   ) -> ScheduledPickup:
    """Store a checked pickup through the Pickup object and return the stored row. Raises
    ScheduledPickupDuplicate and ScheduledPickupInvalid as the insert would, and FlowsUnavailable when
    no usable answer came and the pickup isn't stored (it never will be: `_settle`).
    `before_send(pickup_id)` runs before the command goes out; when it raises, nothing is sent."""
    pickup_id = await run_db("pickup_flow.next_id", _next_id)
    if before_send is not None:
        await before_send(pickup_id)
    try:
        got = await flows_client.run(PICKUP_SCHEDULE, pickup_id, req, step=lambda: write(pickup_id, req),
                                     idempotency_key=f"pickup-{pickup_id}-schedule")
        if got.outcome == "duplicate":
            raise ScheduledPickupDuplicate()
        if got.outcome == "refused" and got.error is not None:
            raise ScheduledPickupInvalid(message=got.error.message, data=got.error.data)
        return _read(PICKUP_SCHEDULE, pickup_id, got, "stored")
    except flows_client.FlowsUnavailable:
        row = await asyncio.shield(_settle_soon(pickup_id, req, "unanswered"))
        if not _kept(row, req):
            raise   # it never got in (or another pickup took the id), and now never will
        # The write got in: the Pickup object times it, or has already made it. Either way it's stored.
        return to_schema(row)
    except asyncio.CancelledError:
        # The caller gave up with the command out (a check-in's deadline). Settle it all the same, so a
        # write that lands later finds the cancelled row, or the row it stored stays timed.
        await asyncio.shield(_settle_soon(pickup_id, req, "abandoned"))
        raise


async def got_in(pickup_id: int, req: SchedulePickup) -> bool:
    """Whether a command whose process died before its answer came stored its pickup. If it didn't, it never
    will (`_settle`), so the pickup can be made again."""
    row = await run_db("pickup_flow.settle", _settle, pickup_id, req, datetime.now(timezone.utc))
    kept = _kept(row, req)
    log.warning("scheduled_pickup_cut_off", pickup_id=pickup_id, team_id=req.team_id, kept=kept, status=row.status)
    return kept


async def cancel(team_id: int, pickup_id: int) -> tuple[PickupOutcome, Optional[ScheduledPickup]]:
    """Cancel through the Pickup object, which drops its timer once the row is cancelled, and return
    what happened with the row. When Restate doesn't answer, the row is cancelled here, as the object's
    own step would: the owner can always call a pickup off, and a timer the object still holds then
    finds it ended and stops."""
    try:
        got = await flows_client.run(PICKUP_CANCEL, pickup_id, CancelPickup(team_id=team_id),
                                     step=lambda: cancel_step(pickup_id, team_id),
                                     idempotency_key=f"pickup-{pickup_id}-cancel-{uuid.uuid4()}")
        return got.outcome, _read(PICKUP_CANCEL, pickup_id, got, *CANCEL_OUTCOMES)
    except flows_client.FlowsUnavailable:
        log.warning("scheduled_pickup_cancel_unanswered", pickup_id=pickup_id, team_id=team_id)
        got = await cancel_step(pickup_id, team_id)
        return got.outcome, _row(got)


# ------------------------------- steps (flows -> the backend) ------------------------------- #


async def write(pickup_id: int, req: SchedulePickup) -> PickupAnswer:
    if not await run_db("pickup_flow.handed_out", _handed_out, pickup_id):
        log.error("scheduled_pickup_id_not_handed_out", pickup_id=pickup_id, team_id=req.team_id)
        return answer("conflict", error=PickupRefusal(error_code="SCHEDULED_PICKUP_ID_TAKEN",
                                                      message="That id was never handed out for a pickup"))
    now = datetime.now(timezone.utc)
    try:
        row = await run_db("pickup_flow.write", _store, pickup_id, req, now)
    except ScheduledPickupDuplicate as exc:
        return answer("duplicate", error=PickupRefusal(error_code=exc.error_code, message=exc.message))
    except ScheduledPickupInvalid as exc:
        return answer("refused", error=PickupRefusal(error_code=exc.error_code, message=exc.message,
                                                     data=exc.data))
    if not _same(row, req):
        log.error("scheduled_pickup_id_taken", pickup_id=pickup_id, team_id=req.team_id)
        return answer("conflict", error=PickupRefusal(error_code="SCHEDULED_PICKUP_ID_TAKEN",
                                                      message="That id is another pickup's"))
    log.info("scheduled_pickup_stored", pickup_id=pickup_id, team_id=row.team_id, add=row.add_player_id,
             drop=row.drop_player_id, day=row.scoring_period_id, not_before_at=row.not_before_at.isoformat())
    return answer("stored", row)


async def cancel_step(pickup_id: int, team_id: int) -> PickupAnswer:
    """Call the pickup off. One whose waiver claim is in has the claim taken back at ESPN first, and stays as it is when that
    can't be done (`claim_kept`)."""
    now = datetime.now(timezone.utc)
    if (held := await run_db("pickup_flow.hold_claim", _hold_claim, team_id, pickup_id, now)) is not None:
        outcome = await ScheduledPickupService.take_back(held[0], now, *held[1:])
        log.info("scheduled_pickup_claim_back", team_id=team_id, pickup_id=pickup_id, outcome=outcome)
        return answer(outcome, await run_db("pickup_flow.get", _get, pickup_id))
    found = await run_db("pickup_flow.cancel", _cancel_pickup, team_id, pickup_id, now)
    if found is None:
        return answer("not_found")
    prior, row = found
    if prior == PENDING:
        log.info("scheduled_pickup_cancelled", team_id=team_id, pickup_id=pickup_id)
        return answer("cancelled", row)
    return answer("in_progress" if prior == IN_PROGRESS else "not_pending", row)


async def attempt(pickup_id: int) -> PickupAnswer:
    """One attempt at the row, if it is due, and the owner emailed when it settles. `waiting` when it
    isn't due yet, another attempt holds it or another of the team's pickups is being made, `settled`
    when it had already ended (a rerun of this step finds it so)."""
    now = datetime.now(timezone.utc)
    if not settings.roster_writes_enabled:
        await run_db("pickup_flow.hold_back", _hold_back, pickup_id, now, now + RETRY)
        claimed = None
    else:
        claimed = await run_db("pickup_flow.claim", _claim_due, now, pickup_id)
    if claimed is not None:
        result = await ScheduledPickupService.attempt_claimed(claimed, now)
        if result is not None:   # None: the row stopped being this attempt's, and its holder reports it
            await flow_emails.pickup_result(result)
    row = await run_db("pickup_flow.get", _get, pickup_id)
    if row is None:
        return answer("not_found")
    if claimed is not None:
        return answer("attempted", row)
    # Still due, so held up by the team's other pickup: soon, but not at once
    return answer("waiting" if row.status == PENDING else "settled", row,
                  not_before=datetime.now(timezone.utc) + TEAM_BUSY)
