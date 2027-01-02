"""The sample week's asks (services/desks/sample_week): the Week desk's own (schemas/week_desk.py), each with
what the visitor has sent in the demo so far.

A real team's sends go to ESPN and its next read shows them. The demo has nowhere to send to, so the
browser keeps the list (`Sent`, oldest first) and the server works the week out after it.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Optional, Self, Union

from pydantic import ConfigDict, Field, field_validator, model_validator
from typestry import features

from cv_core.sports import NBA, SPORTS, SportKey
from schemas.breakout import BreakoutCandidateResp
from schemas.common import ApiModel, BaseResponse
from schemas.handed_on import HandedOn
from schemas.matchup import PastWeek
from schemas.scheduled_pickup import ScheduledPickupListData
from schemas.stream_lane import LaneNotify, StreamLaneListData, StreamLanePlan
from schemas.team_week import MAX_DAYS, MAX_FA, TZ_MAX, LockPlan, PlanOp, TerminalPlanReq
from schemas.teams import ScheduleGame
from schemas.week_desk import Moves, WeekDeskData, WeekDeskMarketReq, WeekDeskReq

# More than anyone sends in a demo that starts over with each load of the page.
MAX_SENT = 200
# A day of the sample's one week, Monday to Sunday.
Day = Annotated[int, Field(ge=0, lt=7)]


# A plan's answer has the send that makes it, which the browser adds to its list as it is. Without this its fields
# with a default would be always there in the answer only, and the document would have the model twice, under two names.
TOLD_BACK = ConfigDict(json_schema_serialization_defaults_required=False)


class SentLineup(ApiModel):
    """A day's lineup moves, [player id, slot id] each. They hold for the later days too, up to one
    with moves of its own."""
    do: Literal["lineup"]
    day: Day
    moves: Moves


class SentDay(ApiModel):
    """A day's whole lineup, [player id, slot id] each."""
    day: Day
    lineup: Moves


class SentLineups(ApiModel):
    """Several days' lineups, made in turn, soonest first: each as the moves that make it once those
    before it are carried into its day."""
    do: Literal["lineups"]
    days: list[SentDay] = Field(min_length=1, max_length=MAX_DAYS)


class SentRoster(ApiModel):
    """An add, a drop or both."""
    model_config = TOLD_BACK

    do: Literal["roster"]
    add: Optional[int] = None
    drop: Optional[int] = None


class SentPickup(ApiModel):
    """A pickup scheduled for a later day. Its id is its place in the list, from 1."""
    model_config = TOLD_BACK

    do: Literal["pickup"]
    add: int
    drop: Optional[int] = None
    day: Day
    start_over_idle: bool = False                # on a full lineup he starts over a starter with no game
    claim_on_waivers: bool = False               # he is claimed if he is still on waivers the evening before


class SentCancel(ApiModel):
    do: Literal["cancel_pickup"]
    id: int


class SentLane(ApiModel):
    """A stream lane started on the plan shown for it. Its id is its place in the list, from 1."""
    # The plan is an object here, checked by hand: a model both asked with and answered is documented
    # twice, under two new names, and the app's stream lane types are made from the one it has.
    do: Literal["lane"]
    player: int
    notify: LaneNotify = "email"
    plan: dict[str, Any] = Field(description="The plan as `POST /week/sample/lane-plan` gave it")

    @field_validator("plan")
    @classmethod
    def _is_a_plan(cls, plan: dict[str, Any]) -> dict[str, Any]:
        StreamLanePlan.model_validate(plan)
        return plan


class SentLaneUpdate(ApiModel):
    do: Literal["update_lane"]
    id: int
    status: Optional[Literal["active", "paused"]] = None
    notify: Optional[LaneNotify] = None


class SentLaneStop(ApiModel):
    do: Literal["stop_lane"]
    id: int


class SentProtect(ApiModel):
    """The roster lock on a player, set or lifted."""
    do: Literal["protect", "unprotect"]
    player: int


Sent = Annotated[
    Union[SentLineup, SentLineups, SentRoster, SentPickup, SentCancel, SentLane, SentLaneUpdate, SentLaneStop,
          SentProtect],
    Field(discriminator="do"),
]


# The ones a write planned in the terminal makes.
Planned = Annotated[Union[SentLineup, SentLineups, SentRoster, SentPickup, SentCancel, SentProtect], Field(discriminator="do")]


class SampleBase(ApiModel):
    sent: list[Sent] = Field(default_factory=list, max_length=MAX_SENT,
                             description="What was sent in the demo so far, oldest first")


class SampleOf(SampleBase):
    """What is asked of one sport's sample."""
    sport: SportKey = Field(default="nba", description="Whose sample week: any but basketball's is one week, to look at")

    @model_validator(mode="after")
    def _others_are_to_look_at(self) -> Self:
        if self.sport != NBA.key and self.sent:
            raise ValueError(f"the {SPORTS[self.sport].name.lower()} sample takes nothing sent to it")
        return self


class SampleDeskReq(SampleOf, WeekDeskReq):
    """One ask of the sample desk. `read` changes nothing: the sample never moves on its own."""

    @model_validator(mode="after")
    def _others_are_one_week(self) -> Self:
        if self.sport != NBA.key and self.period is not None:
            raise ValueError(f"the {SPORTS[self.sport].name.lower()} sample is one week")
        return self


class SampleMarketReq(SampleOf, WeekDeskMarketReq):
    """The sample's free agents weighed against the week on the desk."""


class SampleLaneReq(SampleOf):
    player_id: int = Field(gt=0, description="The player whose spot to stream")


class SampleDeskData(WeekDeskData):
    """A real desk reads these from their own routes."""
    pickups: ScheduledPickupListData
    lanes: StreamLaneListData
    protected: list[int] = Field(description="The protected players")


class SampleDeskResp(BaseResponse):
    data: Optional[SampleDeskData] = None


class SampleWeekData(ApiModel):
    """What never changes about the sample."""
    team_name: str
    breakouts: list[BreakoutCandidateResp]
    schedules: dict[str, list[ScheduleGame]] = Field(description="Each NBA team's games that week")
    past_weeks: list[PastWeek]


class SampleWeekResp(BaseResponse):
    data: Optional[SampleWeekData] = None


# ------------------------------- the terminal on the demo ------------------------------- #
# The terminal pane's asks of the sample (services/desks/sample_week/terminal.py), each a real team's own
# (schemas/team_week.py) with what was sent in the demo so far.

Tz = Annotated[Optional[str], Field(default=None, max_length=TZ_MAX,
                                    description="IANA time zone for tip times (America/Chicago); default ET")]


class SampleTerminalWeekReq(SampleBase):
    tz: Tz = None
    market: bool = Field(default=False, description="Also name the sample's free agents")


class SampleTerminalMacroReq(SampleBase):
    day: Optional[int] = Field(default=None, ge=0, lt=MAX_DAYS,
                               description="The day the prompt is in, by index in the week; default today")
    n: Optional[int] = Field(default=None, ge=1, le=MAX_FA, description="How many `@fa` names; default 10")
    tz: Tz = None


class SampleTerminalPlanReq(SampleBase, TerminalPlanReq):
    """A write the terminal asks to plan on the sample. The sample has no chips: Dime doesn't answer there."""
    op: PlanOp


class SampleTerminalPlanData(ApiModel):
    plan: Union[Annotated[features.WritePlan, HandedOn()], LockPlan] = Field(
        description="What the write does, as the shell prints it. It has no id: the sample keeps no plans")
    sent: Planned = Field(description="What a `y` adds to `sent`")


class SampleTerminalPlanResp(BaseResponse):
    data: Optional[SampleTerminalPlanData] = None
