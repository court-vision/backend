"""
The messages of the durable flows on Restate (Backboard row `restate-flows`): what the backend sends
the flows service as commands, and what its step routes (api/v1/internal/flows.py) take and answer.
Scheduled pickups, stream lanes and what the user asks Dime to do at a time.

These models are the only place a message is described. `api/contract.py` writes them out as the
backend's contract, the type registry generates the flows service's Go types from that, and CI
publishes a change (.github/workflows/contract.yml). So what a field is and what an id counts are
said here, in the docstrings and descriptions, and show up beside the type on the other side.

**A change has to suit a build that doesn't have it yet.** The two ends deploy at different times, and
Restate keeps a command and its answer in its journal across a deploy. So a message only gains fields
that may be left out, and a set of words only gains words. Anything else is a new message beside the
old one; what is going away is marked `deprecated` in one release and deleted in a later one. The
registry's check refuses the rest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal, Mapping, Optional

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from pydantic.annotated_handlers import GetJsonSchemaHandler
from pydantic_core import CoreSchema

from schemas.common import BaseResponse


class Message(BaseModel):
    """A field a reader doesn't know is ignored, so a writer may gain an optional one before every
    reader has it; one with a wrong or missing value is refused. A string under a field is its
    description in the contract."""

    model_config = ConfigDict(extra="ignore", frozen=True, use_attribute_docstrings=True)


@dataclass(frozen=True)
class Words:
    """What each word of a Literal means, for the contract (`x-enum-descriptions`, in the words' order).
    Writing the contract fails on a word that has no meaning here."""

    says: Mapping[str, str]

    def __get_pydantic_json_schema__(self, core: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        schema = handler(core)
        schema["x-enum-descriptions"] = [self.says[word] for word in schema["enum"]]
        return schema


# ------------------------------- ids ------------------------------- #
# Named (`type`), so each stays a type of its own in the contract and in Go, where one can't be passed
# for another.

type UserId = Annotated[int, Field(gt=0, description="a Court Vision user (usr.users.id)")]
type TeamId = Annotated[int, Field(gt=0, description="a team someone saved in Court Vision (usr.teams.team_id), "
                                                     "not an NBA team")]
type EspnPlayerId = Annotated[int, Field(gt=0, description="a player in ESPN's numbering, not the NBA's "
                                                           "(nba.players.id)")]
type EspnDayId = Annotated[int, Field(gt=0, description="a day of the season in ESPN's count (its scoringPeriodId)")]
type PickupId = Annotated[int, Field(gt=0, description="a scheduled pickup (usr.scheduled_pickups.id)")]
type LaneId = Annotated[int, Field(gt=0, description="a stream lane (usr.stream_lanes.id)")]
type AskId = Annotated[int, Field(gt=0, description="something a user asked Dime to do at a time (usr.ai_asks.id)")]
type ConversationId = Annotated[int, Field(gt=0, description="a conversation with Dime (usr.ai_conversations.id)")]


# ------------------------------- pickups ------------------------------- #

type PickupOutcome = Annotated[
    Literal["stored", "duplicate", "refused", "conflict",
            "cancelled", "not_pending", "in_progress", "not_found",
            "attempted", "waiting", "settled"],
    Field(description="What a step did about a pickup. An answer, never an error, so nothing retries a step that "
                      "gave one."),
    Words({
        "stored": "write: the row is in (this call's, or an earlier run of it)",
        "duplicate": "write: that player already has a pending pickup on the team",
        "refused": "write: the player to drop holds an active stream lane",
        "conflict": "write: the id is another pickup's, or one the table's sequence never handed out",
        "cancelled": "cancel: it was pending, and now it is off",
        "not_pending": "cancel: it had already ended",
        "in_progress": "cancel: an attempt has its move out with no answer yet, so it can't be called back",
        "not_found": "cancel, attempt: no such pickup of this team's",
        "attempted": "attempt: this call ran the attempt (the row says how it went)",
        "waiting": "attempt: not due yet, or another attempt holds it",
        "settled": "attempt: it had already ended",
    }),
]


class SchedulePickup(Message):
    """A pickup the backend has checked against the board and the pool, to store and to make at its time."""

    user_id: UserId
    """whose pickup it is"""
    team_id: TeamId
    """the team it is for"""
    add_player_id: EspnPlayerId
    """the free agent to add"""
    drop_player_id: Optional[EspnPlayerId] = None
    """the player to release; none when a seat is open"""
    add_name: str
    """the add's name, for the emails and the desk"""
    add_team: Optional[str] = None
    """the add's NBA team, abbreviated"""
    drop_name: Optional[str] = None
    """the drop's name"""
    drop_team: Optional[str] = None
    """the drop's NBA team, abbreviated"""
    scoring_period_id: EspnDayId
    """the day the pickup is for"""
    nba_date: date
    """that day on the calendar"""
    not_before_at: AwareDatetime
    """when the first attempt is made"""
    deadline_at: Optional[AwareDatetime] = None
    """the day's first tip, after which it has expired; none: until the day passes"""
    made_by_autopilot: bool = False
    """whether Dime scheduled it"""


class CancelPickup(Message):
    """Call a pickup off, if it is this team's and nothing is making it right now."""

    team_id: TeamId
    """the team the caller owns"""


class PickupRefusal(Message):
    """Why a pickup wasn't stored, for the desk to show."""

    error_code: str
    """the API's code for it"""
    message: str
    """the sentence the desk shows"""
    data: Optional[dict[str, Any]] = None
    """what the desk needs to explain it"""


class PickupAnswer(Message):
    """What a step or a command answers about one pickup."""

    outcome: PickupOutcome
    """what happened"""
    pickup: Optional[dict[str, Any]] = None
    """the pickup as the desk shows it (a ScheduledPickup), passed on unread"""
    due_at: Optional[AwareDatetime] = None
    """when the next attempt is due, while it is pending: the flow's timer"""
    error: Optional[PickupRefusal] = None
    """duplicate, refused, conflict: why"""


class PickupStepResp(BaseResponse):
    """The envelope around a pickup step's answer."""

    data: Optional[PickupAnswer] = None


# ------------------------------- stream lanes ------------------------------- #

type LaneStatus = Annotated[
    Literal["active", "paused", "ended"],
    Field(description="Where a stream lane stands."),
    Words({
        "active": "it decides who holds its spot, day by day",
        "paused": "it waits for the user: nothing is decided and nothing is scheduled",
        "ended": "it is over (stopped, or its matchup is)",
    }),
]

type LaneNotify = Annotated[
    Literal["email", "desk"],
    Field(description="Where the owner hears what a lane did."),
    Words({"email": "by email, and on the desk", "desk": "on the desk only"}),
]

type LaneOutcome = Annotated[
    Literal["stored", "exists", "limit", "changed", "busy", "ended", "not_found", "late", "looked"],
    Field(description="What a step did about a team's stream lanes. An answer, never an error, so nothing retries "
                      "a step that gave one."),
    Words({
        "stored": "start: the lane is in (this call's, or an earlier run of it)",
        "exists": "start: that spot already has an open lane",
        "limit": "start: the team has as many open lanes as it may",
        "changed": "change: done (by this call, or an earlier run of it)",
        "busy": "change: the lane's pickup is being made right now, so it can't be called off",
        "ended": "change: the lane had already ended",
        "not_found": "change: no such lane of this team's",
        "late": "start, change: the caller had stopped waiting by the time it ran, so nothing was done",
        "looked": "decide: every decision that was due has been made, or put off to a time",
    }),
]


class LanePlan(Message):
    """The projection of a lane that is planned together with one that starts now."""

    lane_id: LaneId
    """the other lane"""
    attempts: int
    """how many decisions it had made when it was read: once it has made another, its own plan stands"""
    projection: dict[str, Any]
    """who holds its spot each day, as the backend stores it, passed on unread"""


class StartLane(Message):
    """A stream lane the backend has checked and planned, to store and to decide day by day."""

    lane_id: LaneId
    """the id it will have, taken from the table's sequence before the call"""
    user_id: UserId
    """whose lane it is"""
    team_id: TeamId
    """the team it is on"""
    holder_player_id: EspnPlayerId
    """the player whose spot it streams"""
    holder_name: str
    """his name, for the emails and the desk"""
    holder_team: Optional[str] = None
    """his NBA team, abbreviated"""
    start_period: EspnDayId
    """the first day it decides"""
    start_date: date
    """that day on the calendar"""
    end_period: EspnDayId
    """the matchup's last day, and the lane's"""
    end_date: date
    """that day on the calendar"""
    first_decision_at: AwareDatetime
    """when the first decision is made: the first moment a pickup for its first day can go"""
    notify: LaneNotify
    """where the owner hears what it did"""
    projection: dict[str, Any]
    """who holds the spot each day, as the backend stores it, passed on unread"""
    others: list[LanePlan]
    """the team's other lanes that were planned again with it"""
    reason: Optional[str] = None
    """why it was started, when Dime proposed it"""
    detail: Optional[str] = None
    """Dime's own words for that"""
    good_until: AwareDatetime
    """when the caller stops waiting: a write that would land later doesn't"""


class ChangeLane(Message):
    """Pause, resume or stop one of the team's stream lanes, or change where its owner hears of it."""

    lane_id: LaneId
    """which lane"""
    team_id: TeamId
    """the team the caller owns"""
    status: Optional[LaneStatus] = None
    """what it becomes; none: it stays as it is"""
    notify: Optional[LaneNotify] = None
    """where its owner hears of it from now on; none: as before"""
    reason: Optional[str] = None
    """why, for the lane's history (paused_by_user, stopped, matchup_over, ...)"""
    detail: Optional[str] = None
    """more about why, in words"""
    next_period: Optional[EspnDayId] = None
    """resuming: the next day it decides"""
    next_decision_at: Optional[AwareDatetime] = None
    """resuming: when that decision is made"""
    good_until: AwareDatetime
    """when the caller stops waiting: a change that would land later doesn't"""


class PickupTimer(Message):
    """A pickup a lane's step stored, for the flow to time."""

    pickup_id: PickupId
    """which pickup"""
    due_at: AwareDatetime
    """when its next attempt is due"""


class LaneAnswer(Message):
    """What a step or a command answers about a team's stream lanes."""

    outcome: LaneOutcome
    """what happened"""
    lane: Optional[dict[str, Any]] = None
    """the lane as the desk shows it (a StreamLane), passed on unread"""
    due_at: Optional[AwareDatetime] = None
    """when the team's next decision is due: the flow's timer. None with no active lane"""
    timed: list[PickupTimer]
    """the pickups the team's lanes have waiting, each with its time"""
    dropped: list[PickupId]
    """the pickups this step called off, whose timers go"""


class LaneStepResp(BaseResponse):
    """The envelope around a lane step's answer."""

    data: Optional[LaneAnswer] = None


# ------------------------------- asks ------------------------------- #

type AskOutcome = Annotated[
    Literal["stored", "limit", "cancelled", "closed", "not_found", "late", "looked"],
    Field(description="What a step did about a team's asks. An answer, never an error, so nothing retries a step "
                      "that gave one."),
    Words({
        "stored": "schedule: the ask is in (this call's, or an earlier run of it)",
        "limit": "schedule: the team has as many asks waiting as it may",
        "cancelled": "cancel: it was waiting, and now it is off (by this call, or an earlier run of it)",
        "closed": "cancel: it had already run or closed",
        "not_found": "cancel: no such ask of this team's",
        "late": "schedule: the caller had stopped waiting by the time it ran, so nothing was done",
        "looked": "run: the asks that were due have started, closed, or wait for the check-in running now",
    }),
]


class ScheduleAsk(Message):
    """Something the user asked Dime to do at a time, checked by the backend, to store and to run then."""

    ask_id: AskId
    """the id it will have, taken from the table's sequence before the call"""
    user_id: UserId
    """who asked"""
    team_id: TeamId
    """the team it is about"""
    conversation_id: ConversationId
    """the chat it was asked in"""
    what: str
    """what to do, in the user's words"""
    due_at: AwareDatetime
    """when to do it"""
    good_until: AwareDatetime
    """when the caller stops waiting: a write that would land later doesn't"""


class CancelAsk(Message):
    """Call off an ask that hasn't run yet."""

    ask_id: AskId
    """which ask"""


class Look(Message):
    """Something the object waits on has changed: look now rather than at its time."""

    why: str
    """what changed, for the logs"""


class AskAnswer(Message):
    """What a step or a command answers about a team's asks."""

    outcome: AskOutcome
    """what happened"""
    due_at: Optional[AwareDatetime] = None
    """when the team's asks are looked at next: the flow's timer. None with none waiting"""


class AskStepResp(BaseResponse):
    """The envelope around an ask step's answer."""

    data: Optional[AskAnswer] = None


# ------------------------------- timers ------------------------------- #

type TimedObject = Annotated[
    Literal["Pickup", "Lane", "Ask"],
    Field(description="An object of the flows service that holds a timer for rows in the database."),
    Words({
        "Pickup": "one scheduled pickup, by its id",
        "Lane": "a team's stream lanes, by the team's id",
        "Ask": "a team's asks, by the team's id",
    }),
]


class Timer(Message):
    """When an object has to look next, as the database has it."""

    object: TimedObject
    """which kind of object"""
    key: str
    """which one"""
    due_at: AwareDatetime
    """when it is due"""


class Timers(Message):
    """Every timer the database's rows call for: what the flows service restores its own from."""

    timers: list[Timer]
    """one per object that has something waiting"""


class TimersStepResp(BaseResponse):
    """The envelope around the timers."""

    data: Optional[Timers] = None


# ------------------------------- commands ------------------------------- #


@dataclass(frozen=True)
class Command[In: Message, Out: Message]:
    """A handler of the flows service that the backend calls through Restate's ingress, at
    /{object}/{key}/{handler} (services/flows_client.py)."""

    object: str
    handler: str
    takes: type[In]
    answers: type[Out]
    says: str


PICKUP_SCHEDULE = Command("Pickup", "schedule", SchedulePickup, PickupAnswer,
                          "Store the pickup and time its first attempt.")
PICKUP_CANCEL = Command("Pickup", "cancel", CancelPickup, PickupAnswer, "Call it off and drop its timer.")

LANE_START = Command("Lane", "start", StartLane, LaneAnswer, "Store the lane and time the team's next decision.")
LANE_CHANGE = Command("Lane", "change", ChangeLane, LaneAnswer,
                      "Pause, resume or stop a lane, and time what is left. A pause or a stop calls off its pickup.")
ASK_SCHEDULE = Command("Ask", "schedule", ScheduleAsk, AskAnswer, "Store the ask and time it.")
ASK_CANCEL = Command("Ask", "cancel", CancelAsk, AskAnswer, "Call the ask off and time what is left.")
ASK_LOOK = Command("Ask", "look", Look, AskAnswer,
                   "Run the team's asks that are due: its check-in has ended, so the ones that waited for it can go.")

# Every command the backend sends, for the contract.
COMMANDS: tuple[Command, ...] = (PICKUP_SCHEDULE, PICKUP_CANCEL, LANE_START, LANE_CHANGE, ASK_SCHEDULE, ASK_CANCEL,
                                 ASK_LOOK)
