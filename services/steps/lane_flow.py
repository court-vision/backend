"""
A team's stream lanes as a durable flow on Restate (Backboard row `restate-flows`): the Lane object,
keyed by the team, since a team's due lanes are decided together.

    the desk     POST /teams/{id}/stream-lanes   StreamLaneService checks and plans what is asked
    backend  ->  Restate  Lane/{team}/take       `start` (or `update`: pause, resume, stop, notify)
    flows    ->  backend  /flows/lanes/{team}/write      `write`: the row, under its id (or `update_step`)
    flows:   a timer for the team's next decision, held by Restate
    flows    ->  backend  /flows/lanes/{team}/decide     `decide`, at that time: every due decision
    flows:   each pickup a decision scheduled timed by its own Pickup object, and the next decision timed

Every answer says when the team's next decision is due and which of its lanes' pickups are waiting, as
the database has them, so whichever step ran last leaves the right timers: a rerun says the same.

The steps are safe to call twice. `write` finds the lane under its id, `update_step` finds the lane
as the change left it, and `decide` finds nothing due.

**A lane is started, and resumed, once Restate has the command** (James, 2027-01-02, as for a pickup: see
services/steps/pickup_flow.py). The flow tries the step until the backend answers it, so nobody looks afterwards
whether it got in. What Restate didn't take is an error, and nothing was started.

- The same spot twice: a second command for it, from another tab or a phone, goes out under the same
  idempotency key, so Restate itself refuses it, also while the first isn't stored yet (`_asked`).
- A refusal that only the write can find, since something changed in between (the team has as many lanes as it may
  by now, another lane's switch brought the same player), comes after that yes. Then the lane is kept as ended, with
  the reason, and the desk shows it among the ended ones.

A pause or a stop goes the same way, and is done in the database directly too when no answer comes within a moment:
the owner can always stop a lane, and the timers still held for it find nothing to do. The team's commands are
taken in order, so one sent right after the lane it is for finds it stored, and comes before its first decision.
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
from schemas.flows import (
    LANE_TAKE,
    LANE_UPDATE,
    ChangeLane,
    LaneAnswer,
    LaneOutcome,
    PickupTimer,
    StartLane,
    TakeLane,
    UpdateLane,
)
from schemas.stream_lane import StreamLane
from services.moves import flow_emails
from services.clients import flows_client
from services.moves.stream_lane_service import (
    ACTIVE,
    ALREADY_STREAMING,
    ENDED,
    PAUSED,
    RETRY,
    TOO_MANY_LANES,
    StreamLaneBusy,
    StreamLaneEnded,
    StreamLaneExists,
    StreamLaneLimit,
    StreamLaneService,
    _insert_lane,
    _lane_timers,
    _models,
    _open_clause,
    _release_due_lanes,
    _team_lane,
    lane_schema,
)

log = get_logger("lane_flow")

LOOK_FLOOR = timedelta(seconds=30)   # a decision nothing could be done about is not looked at again before this
# What a lane that is kept as ended, since it couldn't start any more, answers
REFUSED_HERE: dict[str, LaneOutcome] = {ALREADY_STREAMING: "exists", TOO_MANY_LANES: "limit"}


# ------------------------------- DB ------------------------------- #


def _asked(team_id: int, player_id: int) -> tuple[int, bool]:
    """How many lanes have been started on the player's spot, and whether an open one streams it. The number makes the
    idempotency key: it stays while one is on its way to be stored, so Restate knows a second command for the spot, and goes up
    with the row, so the spot can be streamed again once that lane has ended."""
    Lane, _ = _models()
    started = Lane.select().where((Lane.team == team_id) & (Lane.original_player_id == player_id)).count()
    return started, Lane.select().where(_open_clause(Lane, team_id) & (Lane.holder_player_id == player_id)).exists()


def _fields(team_id: int, req: TakeLane, now: datetime) -> dict[str, Any]:
    return dict(
        id=req.lane_id, user=req.user_id, team=team_id, holder_player_id=req.holder_player_id,
        holder_name=req.holder_name, holder_team=req.holder_team, original_player_id=req.holder_player_id,
        original_name=req.holder_name, start_period=req.start_period, end_period=req.end_period,
        end_date=req.end_date, status=ACTIVE, notify=req.notify, next_period=req.start_period,
        next_decision_at=req.first_decision_at, attempts=0, projection=req.projection, created_at=now,
        updated_at=now,
    )


async def _stored(team_id: int, lane_id: int) -> Optional[Any]:
    return await run_db("lane_flow.get", _team_lane, team_id, lane_id)


# ------------------------------- commands (the desk -> Restate) ------------------------------- #


def _refusal(outcome: LaneOutcome) -> Exception:
    return {"exists": StreamLaneExists, "limit": StreamLaneLimit, "busy": StreamLaneBusy, "ended": StreamLaneEnded,
            "not_found": lambda: NotFoundError("STREAM_LANE_NOT_FOUND", "Stream lane not found"),
            }.get(outcome, flows_client.FlowsUnavailable)()


async def start(team_id: int, req: TakeLane) -> StreamLane:
    """Have a checked lane stored and decided day by day, and return it as it is stored. Raises StreamLaneExists when its spot
    is streamed already, StreamLaneLimit when the write found the team full at once, and FlowsUnavailable when Restate
    didn't take it, or when it can't be told yet whether it has this lane on the spot or another client's."""
    started, streamed = await run_db("lane_flow.asked", _asked, team_id, req.holder_player_id)
    if streamed:
        raise StreamLaneExists()
    sent = await flows_client.hand_over(LANE_TAKE, team_id, req, step=lambda: write(team_id, req),
                                        idempotency_key=f"{req.holder_player_id}-{started}")
    if sent.ours is False:
        raise StreamLaneExists()
    got = sent.answer
    if got is None and sent.ours is None:
        raise flows_client.FlowsUnavailable()
    if got is not None and got.outcome != "stored":
        raise _refusal(got.outcome)
    if got is not None and got.lane is not None and got.lane.get("id") != req.lane_id:
        raise StreamLaneExists()    # our first send broke off, and another client's command for the spot was the one taken
    return lane_schema(_models()[0](**_fields(team_id, req, datetime.now(timezone.utc))))


async def update(team_id: int, req: UpdateLane, lane: Any = None) -> StreamLane:
    """Change a lane through the team's Lane object, which times what is left, and return it as it is then. `lane`: its row as
    it was read; None when it isn't stored yet. Raises what the change was refused with, and FlowsUnavailable when a resume,
    or a pause of a lane that reads paused, didn't get to Restate, or when the lane to pause or stop isn't stored yet: that then
    waits in line behind it."""
    got, in_line = None, True
    try:
        got = (await flows_client.hand_over(LANE_UPDATE, team_id, req, step=lambda: update_step(team_id, req),
                                            idempotency_key=f"{req.lane_id}-{uuid.uuid4()}")).answer
    except flows_client.FlowsUnavailable:
        # A resume needs its timer, which only the object holds. And a lane that reads paused may have a resume on its way, which
        # only a pause in line behind it can stop
        if req.status == ACTIVE or (lane is not None and req.status == lane.status):
            raise
        in_line = False
    if got is None and req.status == ACTIVE and lane is not None:
        lane.status, lane.next_period, lane.next_decision_at = ACTIVE, req.next_period, req.next_decision_at
        lane.notify, lane.reason, lane.detail = req.notify or lane.notify, None, None
        return lane_schema(lane)
    if got is None:
        log.warning("stream_lane_update_unanswered", team_id=team_id, lane_id=req.lane_id, status=req.status, in_line=in_line)
        got = await update_step(team_id, req)
        if got.outcome == "not_found":
            word = "paused" if req.status == PAUSED else "stopped"
            raise flows_client.FlowsUnavailable(message=f"That stream lane is still being saved, so it isn't {word} yet. " + (
                f"It will be, right after it is saved: reload in a minute to see it {word}" if in_line else
                "The scheduler can't be reached either: try again in a minute"))
    if got.outcome != "changed":
        raise _refusal(got.outcome)
    try:
        return StreamLane.model_validate(got.lane)
    except ValidationError as exc:      # the flow passes the lane on unread, and another build may have written it
        log.error("flows_answer_unusable", handler="Lane", outcome=got.outcome, error=str(exc.errors(include_url=False))[:600])
        raise flows_client.FlowsUnavailable() from exc


# ------------------------------- steps (flows -> the backend) ------------------------------- #


async def _answer(outcome: LaneOutcome, team_id: int, lane: Any = None, *, dropped: Sequence[int] = (),
                  not_before: Optional[datetime] = None) -> LaneAnswer:
    due_at, waiting = await run_db("lane_flow.timers", _lane_timers, team_id, datetime.now(timezone.utc))
    if due_at is not None and not_before is not None:
        due_at = max(due_at, not_before)
    return LaneAnswer(outcome=outcome, lane=lane_schema(lane).model_dump(mode="json") if lane is not None else None,
                      due_at=due_at, timed=[PickupTimer(pickup_id=i, due_at=at) for i, at in waiting],
                      dropped=list(dropped))


async def write(team_id: int, req: TakeLane) -> LaneAnswer:
    now = datetime.now(timezone.utc)
    lane = await run_db("lane_flow.insert", _insert_lane, _fields(team_id, req, now),
                        dict(scoring_period_id=req.start_period, nba_date=req.start_date, action="started", created_at=now,
                             reason=req.reason, detail=req.detail),
                        [(o.lane_id, o.attempts, o.projection) for o in req.others])
    if lane is None or lane.team_id != team_id:
        log.error("stream_lane_not_stored", team_id=team_id, lane_id=req.lane_id, why="team_gone" if lane is None else "id_taken")
        return await _answer("not_found", team_id)
    if lane.status == ENDED and lane.reason in REFUSED_HERE:
        # Its owner may have been told that it started
        log.warning("stream_lane_refused", team_id=team_id, lane_id=req.lane_id, reason=lane.reason)
        return await _answer(REFUSED_HERE[lane.reason], team_id, lane)
    return await _answer("stored", team_id, lane)


async def update_step(team_id: int, req: UpdateLane) -> LaneAnswer:
    lane = await _stored(team_id, req.lane_id)
    if lane is None:
        return await _answer("not_found", team_id)
    if req.status in (None, lane.status) and req.notify in (None, lane.notify):
        return await _answer("changed", team_id, lane)   # this step again, or the step that ran here beside the flow's
    if lane.status == ENDED:
        return await _answer("ended", team_id)
    if req.status == lane.status:
        req = req.model_copy(update={"status": None})
    try:
        dropped = await StreamLaneService.apply_change(lane, req, datetime.now(timezone.utc))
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


# ---- as they were before TakeLane and UpdateLane, for what is on its way while those are deployed. Each caller waited, and
# ---- took a lane that wasn't stored by its `good_until` for one that never would be


async def start_step(team_id: int, req: StartLane) -> LaneAnswer:
    if datetime.now(timezone.utc) > req.good_until and await _stored(team_id, req.lane_id) is None:
        return await _answer("late", team_id)
    return await write(team_id, req)


async def change_step(team_id: int, req: ChangeLane) -> LaneAnswer:
    if req.status == ACTIVE and datetime.now(timezone.utc) > req.good_until:
        return await _answer("late", team_id)
    return await update_step(team_id, req)
