"""
One team's activity log: what was done on the team, and by what, newest first (the Home
desk's team page).

Nothing here is stored for the log: every entry is a row Court Vision already keeps, read
for one team and merged by time (services/desks/team_activity_service.py), and, when the caller
asks for ESPN's side, a move ESPN recorded that no row of ours explains.

  write    a roster write from usr.roster_moves: a lineup or an add/drop sent from the desk
           (`by` you), by auto-lineup, late scratches, daily actions or Dime
  pickup   a scheduled pickup once it settled (executed, skipped, failed, expired), a stream
           lane's and Dime's among them; its own roster writes are not listed again
  lane     a stream lane's history (started, kept, blocked, paused, resumed, ended); a switch
           is the pickup that made it
  checkin  one of Dime's check-ins on the team, with its calls counted
  email    a lineup alert email that went out. Auto-lineup's summary email is not an entry:
           it marks that day's auto-lineup write `emailed`
  espn     a move made on ESPN itself (its app or site): an add, a drop, a waiver claim that
           went through or a lineup change, off ESPN's own transaction list. A move Court
           Vision sent is on that list too and is not listed twice: it stays its `write`

The entries are data, not sentences: the desk words them and prints their clocks in the
viewer's zone. Only the emails the alerts pipeline logs (usr.notification_log) can appear;
the others (a pickup's result, a lane's notice, a late scratch) are not recorded anywhere.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import Field

from schemas.ai import AiCheckinKind, AiCheckinState
from schemas.common import ApiModel, BaseResponse
from schemas.scheduled_pickup import ScheduledPickup
from schemas.stream_lane import StreamLaneEvent

ActivityBy = Literal["you", "auto_lineup", "late_scratch", "daily_actions", "scheduled_pickup",
                     "stream_lane", "dime", "alerts", "espn"]
ActivityKind = Literal["write", "pickup", "lane", "checkin", "email", "espn"]
ActivityMoveAction = Literal["start", "bench", "shift", "add", "drop"]
ActivityWriteStatus = Literal["applied", "applied_unverified", "rejected", "failed", "noop"]


class ActivityMove(ApiModel):
    player_id: Optional[int] = None              # ESPN player id
    nba_player_id: Optional[int] = None          # nba.players.id when known
    name: str
    action: ActivityMoveAction                   # a lineup move's role, or add / drop
    from_slot: Optional[str] = None              # lineup moves: "BE", "UT", "IR", ...
    to_slot: Optional[str] = None
    note: Optional[str] = None                   # the planner's reason: "OUT", "no game today", ...


class ActivityWrite(ApiModel):
    audit_id: int                                # usr.roster_moves row
    kind: Literal["lineup", "transaction"]
    status: ActivityWriteStatus                  # noop: an automation looked and had nothing to change
    moves: list[ActivityMove] = []
    error: Optional[str] = None                  # why it was refused or failed; "in_flight" = never finished
    emailed: bool = False                        # auto-lineup: its summary email went out
    trigger: Optional[str] = None                # late scratches: the player whose status changed


class ActivityCheckin(ApiModel):
    checkin_id: int
    kind: AiCheckinKind
    state: AiCheckinState                        # never running: a check-in is listed once it ended
    manual: bool = False                         # run from the AI desk rather than on the schedule
    reason: Optional[str] = None                 # why it failed, was missed or skipped
    decisions: int = 0                           # calls it logged, holds included
    changes: int = 0                             # of those, the ones that would change something
    sent: int = 0                                # moves it sent on its own


class ActivityEmail(ApiModel):
    type: Literal["lineup_alert", "auto_lineup"]
    moves: int = 0                               # lineup changes the email named
    unfilled: int = 0                            # players with a game it found no seat for
    outcome: Optional[str] = None                # rejected | failed: auto-lineup could not make them
    reason: Optional[str] = None


class ActivityEspn(ApiModel):
    transaction_id: str                          # ESPN's own id for it
    # an add off the free agents, a waiver claim that went through, or a change to the roster as
    # it was (a lineup move, a drop alone)
    how: Literal["free_agent", "waiver", "roster"]
    moves: list[ActivityMove] = []               # adds and drops, and lineup moves with their slots


class ActivityEntry(ApiModel):
    # stable across reads: "w:812", "p:44", "l:9", "c:31", "e:<uuid>", "x:<ESPN's transaction id>"
    id: str
    at: datetime                                 # when it happened (UTC)
    nba_date: Optional[date] = None              # the fantasy day it was for
    by: ActivityBy
    kind: ActivityKind
    conversation_id: Optional[int] = Field(None, description="Dime's: the check-in conversation that explains it")
    spot: Optional[str] = Field(None, description="A stream lane's entry: the player whose roster spot the lane "
                                                  "streams (who held it when the lane started)")
    write: Optional[ActivityWrite] = None
    pickup: Optional[ScheduledPickup] = None
    lane_event: Optional[StreamLaneEvent] = None
    checkin: Optional[ActivityCheckin] = None
    email: Optional[ActivityEmail] = None
    espn: Optional[ActivityEspn] = None


class TeamActivityData(ApiModel):
    team_id: int
    as_of: datetime
    since: datetime                              # the window's start
    entries: list[ActivityEntry] = []            # newest first
    more: bool = False                           # the window held more than `limit`
    espn_read: Optional[bool] = Field(None, description=(
        "ESPN's own list of the team's moves: true when all of the window was read, false when "
        "some or all of it couldn't be (the log then holds Court Vision's rows and whatever was "
        "read). Null when it wasn't asked for, or the team has no ESPN side to read"))


class TeamActivityResp(BaseResponse):
    data: Optional[TeamActivityData] = None
