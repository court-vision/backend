"""
A scheduled pickup as a durable flow on Restate (Backboard row `restate-flows`).

A pickup is a command: nothing scans for due rows, and nothing on a clock or an event bus tries one.

    the desk     POST /teams/{id}/pickups        ScheduledPickupService.schedule checks it
    backend  ->  Restate  Pickups/{team}/take    `schedule` here: an id from the sequence, then the command
    flows    ->  backend  /flows/pickups/{id}/write      `write`: the row (an upsert by id)
    flows:   Pickup/{id} holds a timer for the row's first attempt
    flows    ->  backend  /flows/pickups/{id}/attempt    `attempt`, at that time
    flows:   a timer for the next attempt while the row is pending, or done

The commands, the steps' messages and what each means are in schemas/flows.py; the flows service's
types are generated from there (api/contract.py). A pickup a stream lane schedules is stored by the
lane's own step (services/steps/lane_flow.py), and the lane's flow tells the Pickup object when it is due.

**A pickup is scheduled once Restate has its command** (James, 2027-01-02: "can't we just say it's good after
restate accepts the pickup?"). From then on it will be stored and made, whatever goes down in between: the flow
tries the write until the backend answers it. So `schedule` says yes then, and doesn't look afterwards
whether the row got in. What Restate didn't take is an error, and nothing was scheduled.

- The same player twice: a second command for him, from another tab or a phone, goes out under the same
  idempotency key, so Restate itself refuses it, also while the first isn't stored yet (`_asked`).
- A refusal that only the write can find, since something changed in between (a stream lane took the
  player to drop, or scheduled the same player), comes after that yes. Then the row is kept as failed, with the
  reason in words, and the owner is told, as about any pickup that failed.
- A row stored after its time is past is tried once, found expired, and told.

A cancel goes to the same object (`cancel` -> Pickups/{team}/cancel -> `cancel_step`), which takes a team's
commands in order: one sent right after its pickup finds it stored, and isn't timed yet. The Pickup object then drops its timer. When no
answer comes within a moment, the row is cancelled here too, by the same step, which may run twice.

A pickup whose waiver claim is in has the claim taken back at ESPN before it is cancelled. Of two cancel steps at once one
does that, holding the row as an attempt would, and the other answers that the pickup is held.

The step routes are safe to call twice, which is what lets Restate rerun a step after a crash:
`write` returns the stored row for an id it already has, `cancel_step` finds the row cancelled, and
`attempt` claims the row (bumping `attempts` fences it), so a rerun finds it settled, or held by the
attempt that is still running, and says so.

Dime has nobody to reload the page: when no answer comes to a pickup of its own, or its check-in is cut off with the
command out, it has to know at once whether that one counts toward its caps, and may not make the move a second time.
`got_in` decides it in one statement: the row stays if the write got in, and otherwise a cancelled row takes its id,
which a later write finds and leaves as it is.

The step routes take the pipeline token. `write` stores only under an id the sequence has handed out
(it never takes one a later insert needs), never for an id stored for anyone else, and never a drop
of a player an active stream lane holds (the desk checked that first; the write checks again).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from peewee import IntegrityError
from pydantic import ValidationError

from cv_core.db.models.teams import Team
from cv_core.logging import get_logger
from core.settings import settings
from db.base import db, run_db
from schemas.flows import (
    PICKUP_CALL_OFF,
    PICKUP_TAKE,
    CallOffPickup,
    PickupAnswer,
    PickupOutcome,
    PickupRefusal,
    SchedulePickup,
    TakePickup,
)
from schemas.scheduled_pickup import ScheduledPickup
from services.moves import flow_emails
from services.clients import flows_client
from services.moves.scheduled_pickup_service import (
    CANCELLED,
    FAILED,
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
    _lane_holders,
    _model,
    to_schema,
)

log = get_logger("pickup_flow")

TEAM_BUSY = timedelta(seconds=5)     # another of the team's pickups is being attempted: this one looks again then

# Why a pickup that was scheduled already isn't stored to be made: the row's `reason`, and its `detail` in the words that
# its owner reads on the desk and in the alert
DUPLICATE, LANE_HOLDS_DROP = "duplicate", "drop_is_lane_holder"
REFUSED_HERE = {DUPLICATE: "he was already scheduled",
                LANE_HOLDS_DROP: "a stream lane holds its spot with the player to drop"}

CLAIM_BACK_SECONDS = 15.0       # how long a cancel waits for ESPN to give a claim back: its board, the cancel, and a look that it took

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


def _asked(team_id: int, add_player_id: int) -> tuple[int, bool]:
    """How many pickups of the player the team has ever had, and whether one is waiting. The number makes the
    idempotency key: it stays while one is on its way to be stored, so Restate knows a second command for him, and goes up
    with the row, so he can be scheduled again once that one has ended."""
    Row = _model()
    found = [status for (status,) in Row.select(Row.status).where(
        (Row.team == team_id) & (Row.add_player_id == add_player_id)).tuples()]
    return len(found), PENDING in found


def _get(pickup_id: int):
    Row = _model()
    return Row.get_or_none(Row.id == pickup_id)


def _claim_is_in(team_id: int, pickup_id: int) -> bool:
    Row = _model()
    return (Row.select().where((Row.id == pickup_id) & (Row.team == team_id) & (Row.status == PENDING)
                               & Row.claim_id.is_null(False)).exists())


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
    """Whether a stored row is this command's: a rerun of the write, or the cancelled row `got_in`
    left for it, never another pickup under the same id (another team's or user's, other players,
    another day, or one Dime made where the owner didn't)."""
    return (row.team_id == req.team_id and row.user_id == req.user_id and row.add_player_id == req.add_player_id
            and row.drop_player_id == req.drop_player_id and row.scoring_period_id == req.scoring_period_id
            and bool(row.made_by_autopilot) == req.made_by_autopilot)


def _store(pickup_id: int, req: SchedulePickup, now: datetime):
    """The row under `pickup_id`: the one already stored (a rerun of the step, or `got_in`'s cancelled
    row), or a new one. It is pending, or failed when that player already has a pending pickup on the team or the
    drop is a player an active stream lane holds (the desk checks both before the command). None when the team is
    gone."""
    Row = _model()
    found = Row.get_or_none(Row.id == pickup_id)
    if found is not None:
        return found
    fields, why = _fields(pickup_id, req, now), DUPLICATE
    if req.drop_player_id is not None and req.drop_player_id in _lane_holders(req.team_id):
        why = LANE_HOLDS_DROP
    else:
        try:
            with db.atomic():
                return Row.create(**fields)
        except IntegrityError:
            pass    # he is scheduled already, or the same step ran twice at once
    try:
        with db.atomic():
            return Row.create(**{**fields, "status": FAILED, "reason": why, "detail": REFUSED_HERE[why]})
    except IntegrityError:
        found = Row.get_or_none(Row.id == pickup_id)
        if found is None and Team.get_or_none(Team.team_id == req.team_id) is not None:
            raise
        return found


def _refused_here(row: Any) -> bool:
    return row.status == FAILED and row.reason in REFUSED_HERE


def _settle(pickup_id: int, req: SchedulePickup, now: datetime):
    """Decide a command whose caller died: the row the write stored, if it got in, and otherwise a
    cancelled row under its id (reason flows_unavailable), which a later write finds and keeps. One
    INSERT .. ON CONFLICT DO NOTHING, so the write and this can't both win."""
    Row = _model()
    Row.insert(**{**_fields(pickup_id, req, now), "status": CANCELLED, "reason": "flows_unavailable"}) \
        .on_conflict_ignore().execute()
    return Row.get_by_id(pickup_id)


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
    """The row goes as the desk shows it: the flow passes it on unread, and `_row` reads a cancel's back.
    `not_before`: a pending row isn't due sooner than this."""
    due = due_at(row) if row is not None else None
    if due is not None and not_before is not None:
        due = max(due, not_before)
    return PickupAnswer(outcome=outcome, pickup=to_schema(row).model_dump(mode="json") if row is not None else None,
                        due_at=due, error=error)


def _row(got: PickupAnswer) -> Optional[ScheduledPickup]:
    return ScheduledPickup.model_validate(got.pickup) if got.pickup is not None else None


# ------------------------------- commands (the desk -> Restate) ------------------------------- #


def _refusal(got: PickupAnswer) -> Exception:
    """What the desk is told when the write's answer came in time, and was a no."""
    if got.outcome == "duplicate":
        return ScheduledPickupDuplicate()
    if got.outcome == "refused" and got.error is not None:
        return ScheduledPickupInvalid(message=got.error.message, data=got.error.data)
    log.error("flows_answer_unusable", handler=PICKUP_TAKE.handler, outcome=got.outcome)
    return flows_client.FlowsUnavailable(data={"handler": f"{PICKUP_TAKE.object}.{PICKUP_TAKE.handler}"})


async def schedule(req: SchedulePickup, before_send: Optional[Callable[[int], Awaitable[None]]] = None
                   ) -> ScheduledPickup:
    """Have a checked pickup stored and made, and return it as it is stored. Raises ScheduledPickupDuplicate when that
    player is scheduled already, ScheduledPickupInvalid when the write refused it at once, and FlowsUnavailable when
    Restate didn't take it, or when it can't be told yet whether it has this pickup of him or another client's.
    `before_send(pickup_id)` runs before the command goes out; when it raises, nothing is sent."""
    asked, waiting = await run_db("pickup_flow.asked", _asked, req.team_id, req.add_player_id)
    if waiting:
        raise ScheduledPickupDuplicate()
    pickup_id = await run_db("pickup_flow.next_id", _next_id)
    if before_send is not None:
        await before_send(pickup_id)
    sent = await flows_client.hand_over(PICKUP_TAKE, req.team_id, TakePickup(pickup_id=pickup_id, pickup=req),
                                        idempotency_key=f"{req.add_player_id}-{asked}", step=lambda: write(pickup_id, req))
    if sent.ours is False:
        raise ScheduledPickupDuplicate()
    got = sent.answer
    if got is None and sent.ours is None:
        raise flows_client.FlowsUnavailable()
    if got is not None and got.outcome != "stored":
        raise _refusal(got)
    if got is not None and got.pickup is not None and got.pickup.get("id") != pickup_id:
        raise ScheduledPickupDuplicate()    # our first send broke off, and another client's command for him was the one taken
    return to_schema(_model()(**_fields(pickup_id, req, datetime.now(timezone.utc))))


async def got_in(pickup_id: int, req: SchedulePickup) -> bool:
    """Whether a command of Dime's whose answer never came stored its pickup. If it didn't, it never
    will (`_settle`), so the pickup can be made again."""
    row = await run_db("pickup_flow.settle", _settle, pickup_id, req, datetime.now(timezone.utc))
    if not _same(row, req):
        log.error("scheduled_pickup_id_taken", pickup_id=pickup_id, team_id=req.team_id, why="cut_off")
    never = row.status == CANCELLED and row.reason == "flows_unavailable"
    kept = _same(row, req) and not never and not _refused_here(row)
    log.warning("scheduled_pickup_cut_off", pickup_id=pickup_id, team_id=req.team_id, kept=kept, status=row.status)
    return kept


async def cancel(team_id: int, pickup_id: int) -> tuple[PickupOutcome, Optional[ScheduledPickup]]:
    """Call a pickup off through the team's Pickups object, and return what happened with the row. When no usable answer
    comes, the row is cancelled here, as the object's own step does: the owner can always call a pickup off, and a
    timer that the Pickup object still holds then finds it ended and stops. Raises FlowsUnavailable when it isn't stored yet:
    the cancel then waits in line behind it, and nobody can say yet that it is off.

    Taking a waiver claim back takes ESPN a few seconds, and its owner has to hear whether it is off, so that one is waited for."""
    in_line = True
    wait = CLAIM_BACK_SECONDS if await run_db("pickup_flow.claim_is_in", _claim_is_in, team_id, pickup_id) else flows_client.ANSWER_SECONDS
    try:
        sent = await flows_client.hand_over(PICKUP_CALL_OFF, team_id, CallOffPickup(pickup_id=pickup_id),
                                            idempotency_key=f"cancel-{pickup_id}-{uuid.uuid4()}",
                                            step=lambda: cancel_step(pickup_id, team_id), answer_seconds=wait)
        got = sent.answer
        if got is not None and got.outcome in CANCEL_OUTCOMES and (got.pickup is not None or got.outcome == "not_found"):
            return got.outcome, _row(got)
    except flows_client.FlowsUnavailable:
        in_line = False
    except ValidationError as exc:      # the flow passes the row on unread, and another build may have written it
        log.error("flows_answer_unusable", pickup_id=pickup_id, handler=PICKUP_CALL_OFF.handler,
                  error=str(exc.errors(include_url=False))[:600])
    log.warning("scheduled_pickup_cancel_unanswered", pickup_id=pickup_id, team_id=team_id, in_line=in_line)
    got = await cancel_step(pickup_id, team_id)
    if got.outcome != "not_found":
        return got.outcome, _row(got)
    raise flows_client.FlowsUnavailable(message="That pickup is still being saved, so it isn't cancelled yet. " + (
        "It will be, right after it is saved: reload in a minute to see it gone" if in_line else
        "The scheduler can't be reached either: try again in a minute"))


# ------------------------------- steps (flows -> the backend) ------------------------------- #


async def write(pickup_id: int, req: SchedulePickup) -> PickupAnswer:
    if not await run_db("pickup_flow.handed_out", _handed_out, pickup_id):
        log.error("scheduled_pickup_id_not_handed_out", pickup_id=pickup_id, team_id=req.team_id)
        return answer("conflict", error=PickupRefusal(error_code="SCHEDULED_PICKUP_ID_TAKEN",
                                                      message="That id was never handed out for a pickup"))
    row = await run_db("pickup_flow.write", _store, pickup_id, req, datetime.now(timezone.utc))
    if row is None:
        log.warning("scheduled_pickup_team_gone", pickup_id=pickup_id, team_id=req.team_id)
        return answer("refused", error=PickupRefusal(error_code="TEAM_NOT_FOUND",
                                                     message="That team isn't in Court Vision any more"))
    if not _same(row, req):
        log.error("scheduled_pickup_id_taken", pickup_id=pickup_id, team_id=req.team_id)
        return answer("conflict", error=PickupRefusal(error_code="SCHEDULED_PICKUP_ID_TAKEN",
                                                      message="That id is another pickup's"))
    if _refused_here(row):
        # Its owner may have been told that it is scheduled. A rerun tells them once: the alert's key is the same
        log.warning("scheduled_pickup_refused", pickup_id=pickup_id, team_id=row.team_id, reason=row.reason)
        await flow_emails.pickup_result(ScheduledPickupService._result(row, FAILED, row.detail))
        if row.reason == DUPLICATE:
            no = ScheduledPickupDuplicate()
            return answer("duplicate", row, PickupRefusal(error_code=no.error_code, message=no.message))
        return answer("refused", row, PickupRefusal(
            error_code=ScheduledPickupInvalid.error_code,
            message="A stream lane holds its spot with that player — stop the lane to drop them",
            data={"reason": row.reason, "player_id": row.drop_player_id}))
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
    if prior in (PENDING, CANCELLED):       # cancelled: by the step that ran here beside the flow's, or before it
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
