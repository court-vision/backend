"""
A free-agent pickup a user schedules for a later ESPN day — the week grid's
"pick him up on Thursday" — and what the executor job made of it.

`SchedulePickupReq` names the player to add (ESPN id), optionally the player to
drop, and the ESPN day D. The row that comes back carries its first-attempt
time (`not_before_at`), its deadline (D's first tip-off), and, once settled,
the outcome: executed (with the audit ids and the seat he was given for D),
skipped (he was gone — the no-op), failed (ESPN refused, the connection
expired), expired (D's games started first) or cancelled.

`PickupExecuteReq` / `PickupResult` are the pipeline route's: one result per
row attempted this run, `deferred` meaning it stays pending and waits. A row
that stopped being the run's under it (cancelled, or claimed by a later run)
has no result. A stream lane's pickup carries `lane` (what its email adds), and
the run's `lanes` are the lane decisions a user hears about: a lane that paused,
a day it missed (schemas.stream_lane).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import AwareDatetime, Field

from schemas.common import ApiModel, BaseResponse

PickupStatus = Literal["pending", "executed", "skipped", "failed", "cancelled", "expired"]
PickupOutcome = Literal["executed", "skipped", "failed", "expired", "deferred"]
LaneNotify = Literal["email", "desk"]


class SchedulePickupReq(ApiModel):
    add_player_id: int = Field(gt=0)                           # ESPN player id to pick up
    drop_player_id: Optional[int] = Field(default=None, gt=0)  # ESPN player id to release; omit for an open seat
    scoring_period_id: int = Field(gt=0)                       # the ESPN day the pickup is for (after today)
    proposal_id: Optional[int] = Field(default=None, gt=0)     # the AI desk's chip this schedules (see RosterTransactionReq)


class ScheduledPickupPlayer(ApiModel):
    player_id: int                               # ESPN player id
    name: str
    team: Optional[str] = None                   # NBA tricode
    nba_player_id: Optional[int] = None          # nba.players.id when known (for a card / headshot)


class ScheduledPickup(ApiModel):
    id: int
    team_id: int
    scoring_period_id: int
    nba_date: date
    status: PickupStatus
    reason: Optional[str] = None                 # why it settled, or why it waits
    detail: Optional[str] = None                 # ESPN's sentence / the last error
    add: ScheduledPickupPlayer
    drop: Optional[ScheduledPickupPlayer] = None
    not_before_at: datetime                      # first attempt
    deadline_at: Optional[datetime] = None       # D's first tip-off; None = until the day passes
    next_attempt_at: Optional[datetime] = None   # a deferred retry
    attempts: int = 0
    audit_id: Optional[int] = None               # usr.roster_moves row of the add/drop
    lineup_audit_id: Optional[int] = None        # usr.roster_moves row of the seat-on-D move
    seated_slot_id: Optional[int] = None
    seated_slot: Optional[str] = None            # "UT", "PG", ...; None = bench
    created_at: datetime
    executed_at: Optional[datetime] = None
    lane_id: Optional[int] = None                # a stream lane's pickup (the lane decides and cancels it)


class ScheduledPickupResp(BaseResponse):
    data: Optional[ScheduledPickup] = None


class ScheduledPickupListData(ApiModel):
    pending: list[ScheduledPickup] = []          # soonest day first
    recent: list[ScheduledPickup] = []           # settled in the last week, newest first


class ScheduledPickupListResp(BaseResponse):
    data: Optional[ScheduledPickupListData] = None


# ------------------------------- Pipeline route ------------------------------- #


MAX_NAMED = 200   # pickups, and lanes, one run may name


class PickupExecuteReq(ApiModel):
    """Without ids, the run takes every due row and lane decision, up to `limit` of each. With ids
    (cron-runner's due events, migration 0069), it takes the rows and lanes named and nothing else:
    each that is due is made, and one that is not due yet is put back on the bus at its own time."""
    limit: int = Field(default=4, ge=1, le=50)   # rows per run; each is several ESPN calls
    now: Optional[AwareDatetime] = None          # clock override for dogfooding, with its offset; omit in production
    pickup_ids: Optional[list[int]] = Field(default=None, max_length=MAX_NAMED)  # these pickups only (and the lanes'),
    lane_ids: Optional[list[int]] = Field(default=None, max_length=MAX_NAMED)    # these lanes' decisions only


class PickupLane(ApiModel):
    """A stream lane's pickup, for its email: the lane, whether it emails at all, and how the
    move compares with the projection shown before it."""
    lane_id: int
    notify: LaneNotify                            # desk: no email
    projected: Optional[ScheduledPickupPlayer] = None   # who the projection had holding the spot that day
    why: Optional[str] = None                     # as_projected | projected_gone | replanned
    last_day: bool = False                        # the matchup's last day: the lane ends with this pickup


class PickupResult(ApiModel):
    pickup_id: int
    team_id: int
    user_id: int
    team_name: str = ""
    outcome: PickupOutcome
    reason: Optional[str] = None
    detail: Optional[str] = None
    add: ScheduledPickupPlayer
    drop: Optional[ScheduledPickupPlayer] = None
    nba_date: date
    scoring_period_id: int
    seated_slot: Optional[str] = None            # executed: where he sits for day D (None = bench)
    verified: Optional[bool] = None              # executed: the re-read showed the add (and the drop gone)
    audit_id: Optional[int] = None
    next_attempt_at: Optional[datetime] = None   # deferred: when it is tried again
    lane_id: Optional[int] = None                # a stream lane's pickup, even when `lane` couldn't be read
    lane: Optional[PickupLane] = None            # a stream lane's pickup


class LaneNotice(ApiModel):
    """A stream lane decision the user hears about (unless the lane is desk-only): it paused
    (`reason`: holder_gone, auth_expired, ...), or a day passed without a decision (blocked, missed)."""
    lane_id: int
    team_id: int
    user_id: int
    team_name: str = ""
    notify: LaneNotify
    action: Literal["paused", "blocked"]
    reason: str
    detail: Optional[str] = None
    holder: ScheduledPickupPlayer                # who holds the lane's spot
    scoring_period_id: Optional[int] = None
    nba_date: Optional[date] = None
    ended: bool = False                           # the lane ended with this notice (no matchup day left)


class PickupExecuteData(ApiModel):
    due: int                                     # due rows this run took (results may hold fewer)
    results: list[PickupResult] = []
    lanes: list[LaneNotice] = []                 # stream lane decisions to tell (switches come as results)
    requeued: int = 0                            # rows and lanes named but not due yet: due again at their time


class PickupExecuteResp(BaseResponse):
    data: Optional[PickupExecuteData] = None


class PickupRunData(ApiModel):
    """cron-runner's scheduled-pickups run (POST /jobs/pickups/run): whether anything was due, and if
    so the run's results and lane notices, as /pickups/execute answers them, and the emails sent."""
    ran: bool                                    # a pickup or a lane decision was named (or, on a hand call, due)
    events: int = 0                              # due events the run was sent (0: a hand call, which looks itself)
    due: int = 0                                 # due rows the run took
    results: list[PickupResult] = []
    lanes: list[LaneNotice] = []
    requeued: int = 0                            # named but not due yet: due again at their time
    emailed: int = 0                             # owners emailed (settled pickups, lane notices)
    email_failed: int = 0                        # emails not sent: no recipient, or the send failed


class PickupRunResp(BaseResponse):
    data: Optional[PickupRunData] = None


# ---- the flows service's step routes (api/v1/internal/flows.py; durable flows on Restate, step 1) ----
#
# Typed by hand on both sides for the pilot (flows/models.py in the flows repo); the catalog in
# cv-core (step 2 of the plan) makes them one model. Business outcomes are answers, not errors, so a
# step that answered is never retried for one.

PickupStepOutcome = Literal[
    "stored", "duplicate", "refused", "conflict",           # write (refused: the drop is a lane's holder;
                                                            # conflict: the id is another pickup's, or never handed out)
    "cancelled", "not_pending", "in_progress", "not_found",  # cancel
    "attempted", "waiting", "settled",                      # attempt (and not_found)
]


class PickupFlowWriteReq(ApiModel):
    """The row the backend checked on the desk's request, for the Pickup object's first step to store
    under the id the backend took from the table's sequence."""

    user_id: int = Field(gt=0)
    team_id: int = Field(gt=0)
    add_player_id: int = Field(gt=0)
    drop_player_id: Optional[int] = Field(default=None, gt=0)
    add_name: str
    add_team: Optional[str] = None
    drop_name: Optional[str] = None
    drop_team: Optional[str] = None
    scoring_period_id: int = Field(gt=0)
    nba_date: date
    not_before_at: AwareDatetime
    deadline_at: Optional[AwareDatetime] = None
    made_by_autopilot: bool = False


class PickupFlowCancelReq(ApiModel):
    team_id: int = Field(gt=0)


class PickupFlowAttemptReq(ApiModel):
    pass


class PickupStepError(ApiModel):
    error_code: str
    message: str
    data: Optional[dict] = None


class PickupStepAnswer(ApiModel):
    outcome: PickupStepOutcome
    pickup: Optional[ScheduledPickup] = None       # the row as the desk shows it
    due_at: Optional[datetime] = None              # pending: when the next attempt is due (the object's timer)
    error: Optional[PickupStepError] = None        # duplicate, refused, conflict: the refusal, for the desk


class PickupStepResp(BaseResponse):
    data: Optional[PickupStepAnswer] = None
