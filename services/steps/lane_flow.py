"""
A team's stream lanes as a durable flow on Restate (Backboard row `restate-flows`): the Lane object,
keyed by the team, since a team's due lanes are decided together.

    the desk     POST /teams/{id}/stream-lanes   StreamLaneService checks and plans what is asked
    backend  ->  Restate  Lane/{team}/start      `start` (or `change`: pause, resume, stop, notify)
    flows    ->  backend  /flows/lanes/{team}/start      `start_step`: the row, under its id
    flows:   a timer for the team's next decision, held by Restate
    flows    ->  backend  /flows/lanes/{team}/decide     `decide`, at that time: every due decision
    flows:   each pickup a decision scheduled timed by its own Pickup object, and the next decision timed

Every answer says when the team's next decision is due and which of its lanes' pickups are waiting, as
the database has them, so whichever step ran last leaves the right timers: a rerun says the same.

The steps are safe to call twice. `start_step` finds the lane under its id, `change_step` finds the lane
as the change left it, and `decide` finds nothing due.

A command whose answer never comes back: a start or a resume carries `good_until`, the moment its
caller stops waiting, and its step does nothing after that. So the caller waits that long, and then the
database says whether it got in. A pause or a stop is done in the database directly: the user can always
stop a lane, and the timers still held for it find nothing to do.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from pydantic import ValidationError

from cv_core.errors import NotFoundError
from cv_core.logging import get_logger
from core.settings import settings
from db.base import run_db
from schemas.flows import LANE_CHANGE, LANE_START, ChangeLane, LaneAnswer, LaneOutcome, PickupTimer, StartLane
from schemas.stream_lane import StreamLane
from services.moves import flow_emails
from services.clients import flows_client
from services.moves.stream_lane_service import (
    ACTIVE,
    ENDED,
    RETRY,
    StreamLaneBusy,
    StreamLaneEnded,
    StreamLaneExists,
    StreamLaneLimit,
    StreamLaneService,
    _insert_lane,
    _lane_timers,
    _release_due_lanes,
    _team_lane,
    lane_schema,
)

log = get_logger("lane_flow")

LOOK_FLOOR = timedelta(seconds=30)   # a decision nothing could be done about is not looked at again before this


# ------------------------------- commands (the desk -> Restate) ------------------------------- #


def _refusal(outcome: LaneOutcome) -> Exception:
    return {"exists": StreamLaneExists, "limit": StreamLaneLimit, "busy": StreamLaneBusy, "ended": StreamLaneEnded,
            "not_found": lambda: NotFoundError("STREAM_LANE_NOT_FOUND", "Stream lane not found"),
            }.get(outcome, flows_client.FlowsUnavailable)()


def _read(got: LaneAnswer, *outcomes: LaneOutcome) -> StreamLane:
    """The lane an answer carries. The flow passes it on unread, so one the desk can't use counts as an
    answer that never came."""
    if got.outcome not in outcomes:
        raise _refusal(got.outcome)
    try:
        return StreamLane.model_validate(got.lane)
    except ValidationError as exc:
        log.error("flows_answer_unusable", handler="Lane", outcome=got.outcome,
                  error=str(exc.errors(include_url=False))[:600])
        raise flows_client.FlowsUnavailable() from exc


async def _stored(team_id: int, lane_id: int) -> Optional[Any]:
    return await run_db("lane_flow.get", _team_lane, team_id, lane_id)


async def start(req: StartLane) -> StreamLane:
    """Store a checked lane through the Lane object. Raises StreamLaneExists and StreamLaneLimit as the
    insert would, and FlowsUnavailable when no answer came and the lane isn't stored (it never will be)."""
    try:
        got = await flows_client.run(LANE_START, req.team_id, req, step=lambda: start_step(req.team_id, req),
                                     idempotency_key=f"lane-{req.lane_id}-start")
        return _read(got, "stored")
    except flows_client.FlowsUnavailable as exc:
        if not exc.maybe_taken:
            raise
        await flows_client.wait_out(req.good_until)
        lane = await _stored(req.team_id, req.lane_id)
        log.warning("stream_lane_start_unanswered", team_id=req.team_id, lane_id=req.lane_id, kept=lane is not None)
        if lane is None:
            raise
        return lane_schema(lane)


async def change(req: ChangeLane) -> StreamLane:
    """Change an open lane through the Lane object, which times what is left."""
    try:
        got = await flows_client.run(LANE_CHANGE, req.team_id, req, step=lambda: change_step(req.team_id, req),
                                     idempotency_key=f"lane-{req.lane_id}-change-{uuid.uuid4()}")
        return _read(got, "changed")
    except flows_client.FlowsUnavailable as exc:
        log.warning("stream_lane_change_unanswered", team_id=req.team_id, lane_id=req.lane_id, status=req.status)
        if req.status != ACTIVE:
            return _read(await change_step(req.team_id, req, direct=True), "changed")
        # A resume needs its timer, which only the object holds: it either got in, or it didn't happen
        if exc.maybe_taken:
            await flows_client.wait_out(req.good_until)
            lane = await _stored(req.team_id, req.lane_id)
            if lane is not None and lane.status == ACTIVE:
                return lane_schema(lane)
        raise


# ------------------------------- steps (flows -> the backend) ------------------------------- #


async def _answer(outcome: LaneOutcome, team_id: int, lane: Any = None, *, dropped: Sequence[int] = (),
                  not_before: Optional[datetime] = None) -> LaneAnswer:
    due_at, waiting = await run_db("lane_flow.timers", _lane_timers, team_id, datetime.now(timezone.utc))
    if due_at is not None and not_before is not None:
        due_at = max(due_at, not_before)
    return LaneAnswer(outcome=outcome, lane=lane_schema(lane).model_dump(mode="json") if lane is not None else None,
                      due_at=due_at, timed=[PickupTimer(pickup_id=i, due_at=at) for i, at in waiting],
                      dropped=list(dropped))


async def start_step(team_id: int, req: StartLane) -> LaneAnswer:
    now = datetime.now(timezone.utc)
    if req.team_id != team_id:
        return await _answer("not_found", team_id)
    if now > req.good_until and await _stored(team_id, req.lane_id) is None:
        return await _answer("late", team_id)
    try:
        lane = await run_db("lane_flow.insert", _insert_lane, dict(
            id=req.lane_id, user=req.user_id, team=team_id, holder_player_id=req.holder_player_id,
            holder_name=req.holder_name, holder_team=req.holder_team, original_player_id=req.holder_player_id,
            original_name=req.holder_name, start_period=req.start_period, end_period=req.end_period,
            end_date=req.end_date, status=ACTIVE, notify=req.notify, next_period=req.start_period,
            next_decision_at=req.first_decision_at, attempts=0, projection=req.projection, created_at=now,
            updated_at=now,
        ), dict(scoring_period_id=req.start_period, nba_date=req.start_date, action="started", created_at=now,
                reason=req.reason, detail=req.detail),
            [(o.lane_id, o.attempts, o.projection) for o in req.others], req.good_until)
    except flows_client.TooLate:
        return await _answer("late", team_id)
    except StreamLaneExists:
        return await _answer("exists", team_id)
    except StreamLaneLimit:
        return await _answer("limit", team_id)
    if lane.team_id != team_id:
        log.error("stream_lane_id_taken", team_id=team_id, lane_id=req.lane_id)
        return await _answer("not_found", team_id)
    return await _answer("stored", team_id, lane)


async def change_step(team_id: int, req: ChangeLane, *, direct: bool = False) -> LaneAnswer:
    """`direct`: the caller does it itself, since Restate didn't answer, so it can't be late."""
    now = datetime.now(timezone.utc)
    lane = await _stored(team_id, req.lane_id)
    if lane is None or req.team_id != team_id:
        return await _answer("not_found", team_id)
    if req.status in (None, lane.status) and req.notify in (None, lane.notify):
        return await _answer("changed", team_id, lane)   # this step again, or the caller's own hand
    if lane.status == ENDED:
        return await _answer("ended", team_id)
    if now > req.good_until and not direct:
        return await _answer("late", team_id)
    if req.status == lane.status:
        req = req.model_copy(update={"status": None})
    try:
        dropped = await StreamLaneService.apply_change(lane, req, now)
    except flows_client.TooLate:
        return await _answer("late", team_id)
    except StreamLaneBusy:
        return await _answer("busy", team_id)
    except StreamLaneEnded:
        return await _answer("ended", team_id)
    return await _answer("changed", team_id, await _stored(team_id, req.lane_id), dropped=dropped)


async def decide(team_id: int) -> LaneAnswer:
    """Make the team's due decisions, and tell its owner of a lane that paused or missed a day."""
    now = datetime.now(timezone.utc)
    if not settings.roster_writes_enabled:
        pushed = await run_db("lane_flow.release", _release_due_lanes, now, now + RETRY, team_id)
        log.info("stream_lanes_writes_disabled", team_id=team_id, due=pushed)
    else:
        for notice in await StreamLaneService.decide_due(now, team_id):
            await flow_emails.lane_notice(notice)
    return await _answer("looked", team_id, not_before=datetime.now(timezone.utc) + LOOK_FLOOR)
