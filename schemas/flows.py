"""
The messages of the durable flows on Restate (Backboard row `restate-flows`): what the backend sends
the flows service as commands, and what its step routes (api/v1/internal/flows.py) take and answer.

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
        "not_found": "cancel, attempt: no such pickup of this team's that the flow times",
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

# Every command the backend sends, for the contract.
COMMANDS: tuple[Command, ...] = (PICKUP_SCHEDULE, PICKUP_CANCEL)
