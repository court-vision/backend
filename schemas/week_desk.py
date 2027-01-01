"""The Week desk, worked out on the features service (services/desks/week_desk.py).

The browser keeps what the user has chosen (`WeekChoices`) and sends it with every ask, with the
press that changes it (`WeekAct`) and what is on screen (`WeekLook`). The answer is the choices the
press leaves and everything the desk draws. The answers are the service's own messages, handed on
(schemas/handed_on.py) but for how long it took (`ms`).
"""
from __future__ import annotations

from typing import Annotated, Literal, Optional, Union

from pydantic import ConfigDict, Field, model_validator
from typestry import features

from schemas.common import ApiModel, BaseResponse
from schemas.handed_on import AsKept, HandedOn
from schemas.lineup_editor import LineupState
from schemas.streamer import StreamerPlayerResp
from schemas.team_week import MAX_DAYS, MAX_DROPPING, MAX_STAGED

# The free agents a desk names at once: the add in the tray, the one under the pointer, the one whose
# stats are open, today's moves' pickups and the open lanes' plans.
MAX_NAMED = 60
MAX_ROWS = 60

# How much of the week a press reads again (services/desks/week_desk.py):
# - kept: nothing. A press on the desk.
# - live: tonight's box scores and our verdicts. A pushed box score, the live timer.
# - lineup: ESPN's board for today too. The lineup timer.
# - all: everything. Opening the desk, coming back to the tab, after anything was sent.
Read = Literal["kept", "live", "lineup", "all"]

Day = Annotated[int, Field(ge=0, lt=MAX_DAYS)]
Staged = Annotated[dict[int, int], Field(max_length=MAX_STAGED, description="Player id -> slot id")]
Moves = Annotated[list[tuple[int, int]], Field(max_length=MAX_STAGED, description="[player id, slot id] pairs")]


class WeekAdd(ApiModel):
    """A free agent picked up: kept in the tray, or previewed under the pointer."""
    model_config = ConfigDict(populate_by_name=True)

    player: int
    drop: Optional[int] = Field(default=None, description="Who leaves for him; null: into an open spot")
    from_: Optional[Day] = Field(default=None, alias="from", description="The day it is scheduled for; null: made now")
    bench: bool = Field(default=False, description=(
        "Scheduled, he joins the bench of a full lineup, where he would start over a starter with no game"))
    took: Optional[int] = Field(default=None, description="The staged drop it took over, given back when it is let go")


class WeekChoices(ApiModel):
    """Everything staged on the desk, none of it on ESPN yet."""
    staged: dict[Day, Staged] = Field(default_factory=dict, description="Per day index, that day's staged moves")
    held: list[Day] = Field(default_factory=list, max_length=MAX_DAYS, description="Days autoslot planned whole")
    before_ir: dict[Day, Staged] = Field(default_factory=dict, description=(
        "Per held day, the places its plan had for those whom an earlier day's IR move puts elsewhere"))
    drops: list[int] = Field(default_factory=list, max_length=MAX_DROPPING, description="Players staged to drop now")
    add: Optional[WeekAdd] = Field(default=None, description="The add kept in the tray")
    mode: Literal["espn", "best"] = Field(default="espn", description="Lineups as set on ESPN, or each day's best")
    view_day: Optional[Day] = Field(default=None, description="The player view's day; null: the desk's own")


class ActMove(ApiModel):
    """Lineup moves on a day: a drag, the move menu."""
    do: Literal["move"]
    day: Day
    moves: Moves


class ActUnmove(ApiModel):
    """One player's move taken back."""
    do: Literal["unmove"]
    day: Day
    player: int


class ActClear(ApiModel):
    """Everything staged on a day let go."""
    do: Literal["clear"]
    day: Day


class ActRow(ApiModel):
    """One of today's moves staged, or taken back."""
    do: Literal["row", "unrow"]
    id: str = Field(max_length=80)


class ActRows(ApiModel):
    """Every one of today's moves that fits staged together."""
    do: Literal["rows"]


class ActAutoslot(ApiModel):
    """Plan these days' best lineups. Today's is the server's own fill, which knows ESPN's locks."""
    do: Literal["autoslot"]
    days: list[Day] = Field(max_length=MAX_DAYS)


class ActDrop(ApiModel):
    """A player staged to drop, or taken back."""
    do: Literal["drop", "undrop"]
    player: int


class ActAdd(ApiModel):
    """Keep an add in the tray; null lets the one there go."""
    do: Literal["add"]
    pick: Optional[WeekAdd] = None


class ActSent(ApiModel):
    """What a send made: those days' moves, those drops (the one an add rode on among them), the add."""
    do: Literal["sent"]
    days: list[Day] = Field(default_factory=list, max_length=MAX_DAYS)
    drops: list[int] = Field(default_factory=list, max_length=MAX_DROPPING)
    add: bool = False


class ActReset(ApiModel):
    """Let go of everything."""
    do: Literal["reset"]


WeekAct = Annotated[
    Union[ActMove, ActUnmove, ActClear, ActRow, ActRows, ActAutoslot, ActDrop, ActAdd, ActSent, ActReset],
    Field(discriminator="do"),
]


class WeekLook(ApiModel):
    """What the user is looking at: it changes what is previewed, never what is staged."""
    add: Optional[WeekAdd] = Field(default=None, description="The free agent under the pointer")
    lane: Optional[int] = Field(default=None, description="The stream lane whose plan is previewed")
    matchup: bool = Field(default=False, description="The matchup view is open")
    stats: Optional[int] = Field(default=None, description="The free agent whose stats are open")


class WeekRowMove(ApiModel):
    player_id: int
    to_slot_id: int


class WeekRowPickup(ApiModel):
    player_id: int


class WeekRowAdd(ApiModel):
    pickup: WeekRowPickup
    drop_player_id: Optional[int] = None


class WeekRow(ApiModel):
    """One of today's moves as `GET /teams/{id}/actions` gave it, the fields staging reads."""
    id: str = Field(max_length=80)
    kind: str = Field(max_length=20)
    moves: list[WeekRowMove] = Field(default_factory=list, max_length=MAX_STAGED)
    transaction: Optional[WeekRowAdd] = None
    blocked_reason: Optional[str] = Field(default=None, max_length=80)


class WeekFreeAgent(ApiModel):
    """A free agent as a search gave him (`StreamerPlayerResp`), the fields the week's math reads."""
    player_id: int
    nba_player_id: Optional[int] = None
    name: str = Field(max_length=80)
    team: str = Field(max_length=8)
    valid_positions: list[str] = Field(default_factory=list, max_length=12)
    injury_status: Optional[str] = Field(default=None, max_length=40)
    acquisition_status: Optional[str] = Field(default=None, max_length=20)
    avg_points_last_n: Optional[float] = None
    avg_points_season: float = 0.0
    game_days: list[Day] = Field(default_factory=list, max_length=MAX_DAYS)
    live_values: Optional[list[float]] = Field(default=None, max_length=MAX_DAYS)
    games_remaining: int = Field(default=0, ge=0)


class WeekDeskBase(ApiModel):
    choices: WeekChoices = Field(default_factory=WeekChoices)
    free_agents: list[WeekFreeAgent] = Field(
        default_factory=list, max_length=MAX_NAMED,
        description="The free agents the choices, the look and the open lanes name, as the searches gave them")


class WeekDeskReq(WeekDeskBase):
    """One ask of the desk. All empty: the week as ESPN holds it."""
    act: Optional[WeekAct] = None
    look: WeekLook = Field(default_factory=WeekLook)
    rows: list[WeekRow] = Field(default_factory=list, max_length=MAX_ROWS, description="Today's moves on screen")
    read: Read = Field(default="kept", description="How much of the week to read again: nothing (a press), tonight's "
                                                   "box scores (live), today's lineup too, or everything")
    boards: Optional[str] = Field(default=None, max_length=40,
                                  description="The `boards_id` the browser holds: the same boards aren't sent again")
    period: Optional[int] = Field(default=None, ge=1, description="Another matchup period than the one under way: a finished one, read-only, or a later one")


class WeekDeskMarketReq(WeekDeskBase):
    """The free agents weighed against the week on the desk."""
    model_config = ConfigDict(populate_by_name=True)

    ask: Literal["week", "day", "drops", "replace"] = Field(
        default="week", description="Everyone by what he adds to the week, or to `day`; one `player` against "
                                    "everyone he could replace; or everyone who could take a roster `player`'s place")
    day: Optional[Day] = Field(default=None, description="The one-day search's day")
    player: Optional[int] = None
    from_: Optional[Day] = Field(default=None, alias="from", description="The day the add is scheduled for")
    pool: Optional[str] = Field(default=None, max_length=40,
                                description="The `pool_id` the browser holds: the same free agents aren't sent again")

    @model_validator(mode="after")
    def _names_its_subject(self) -> "WeekDeskMarketReq":
        if self.ask == "day" and self.day is None:
            raise ValueError("a one-day search names its `day`")
        if self.ask in ("drops", "replace") and self.player is None:
            raise ValueError(f"`{self.ask}` names its `player`")
        return self


class WeekDeskData(ApiModel):
    desk: Annotated[features.DeskView, HandedOn("ms")] = Field(
        description="Everything the desk draws, with the choices the press leaves")
    period: int
    boards_id: str
    boards: AsKept[Optional[list[Optional[LineupState]]]] = Field(
        default=None, description="Each day's lineup as ESPN holds it, for the writes; null when "
                                  "they are the ones the browser said it holds")
    today_day: Optional[int] = Field(default=None, description="The index of ESPN's today in the week")
    periods: list[Optional[int]] = Field(default_factory=list, description="ESPN's day number for each day")
    read_at: int = Field(description="When the week's scores were last read, epoch ms (each board has its own "
                                     "`fetched_at`)")
    live_age_ms: Optional[int] = Field(default=None, description="How old tonight's box scores were when read")
    playing: bool = Field(default=False, description="A game of either roster is on")
    plan_error: Optional[str] = Field(default=None, description="Why autoslot left today alone, if it couldn't be planned")


class WeekDeskResp(BaseResponse):
    data: Optional[WeekDeskData] = None


class WeekDeskMarketData(ApiModel):
    market: Annotated[features.PoolAnswer, HandedOn("ms")] = Field(
        description="The free agents ranked: what each adds, and for whom")
    pool_id: str
    pool: Optional[list[StreamerPlayerResp]] = Field(
        default=None, description="The free agents; null when they are the ones the browser said it holds")


class WeekDeskMarketResp(BaseResponse):
    data: Optional[WeekDeskMarketData] = None
