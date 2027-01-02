"""
A free-agent pickup a user schedules for a later ESPN day — the week grid's
"pick him up on Thursday" — and what became of it.

`SchedulePickupReq` names the player to add (ESPN id), optionally the player to
drop, and the ESPN day D. He takes an open spot of D's lineup by himself; whether he
also starts on a full one, over a starter with no game, is the user's to say
(`start_over_idle`). So is whether to claim a player who is still on waivers the
evening before D (`claim_on_waivers`): a won claim costs the team its place in the
league's waiver order, and without one the pickup waits for him to clear, which
loses him to anybody who claimed him. The row that comes back carries its first-attempt
time (`not_before_at`), its deadline (D's first tip-off), and, once settled,
the outcome: executed (with the audit ids and the seat he was given for D),
skipped (he was gone — the no-op), failed (ESPN refused, the connection
expired), expired (D's games started first) or cancelled.

`PickupResult` is what one attempt made of a row: `deferred` means it stays pending and waits. A row
that stopped being the run's under it (cancelled, or claimed by a later run) has no result. A
stream lane's pickup carries `lane` (what its email adds); `LaneNotice` (schemas.stream_lane) is a
lane decision the owner hears about: a lane that paused, a day it missed.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import Field

from schemas.common import ApiModel, BaseResponse

PickupStatus = Literal["pending", "executed", "skipped", "failed", "cancelled", "expired"]
PickupOutcome = Literal["executed", "skipped", "failed", "expired", "deferred"]
LaneNotify = Literal["email", "desk"]


class SchedulePickupReq(ApiModel):
    add_player_id: int = Field(gt=0)                           # ESPN player id to pick up
    drop_player_id: Optional[int] = Field(default=None, gt=0)  # ESPN player id to release; omit for an open seat
    scoring_period_id: int = Field(gt=0)                       # the ESPN day the pickup is for (after today)
    proposal_id: Optional[int] = Field(default=None, gt=0)     # the AI desk's chip this schedules (see RosterTransactionReq)
    start_over_idle: bool = Field(default=False, description=(
        "On a full lineup he starts over a starter with no game that day; false: he joins the bench. Sent true only "
        "by what showed the user who sits, a chip's pickup too"))
    claim_on_waivers: bool = Field(default=False, description=(
        "Put in a waiver claim when he is still on waivers the evening before and clears on that day; false: wait until he "
        "clears. Sent true only by what told the user that a won claim moves the team to the back of the waiver order. "
        "Refused in a league that bids for its claims"))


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
    start_over_idle: bool = False                # on a full lineup he starts over a starter with no game
    claim_on_waivers: bool = False               # he is claimed if he is still on waivers the evening before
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
