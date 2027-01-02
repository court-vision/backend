"""A team's matchup week as the features service works it out (services/desks/team_week.py).

The ask is the Week desk's what-ifs, as the service reads them (`typestry.features.WeekAsk`); the
answers are the service's own messages, handed on (schemas/handed_on.py). The terminal's writes
(`swap`, `add`, ...) are asked as the shell names them (`TerminalPlanReq`); the write a plan comes
with is typed (`PlanWrite`), since the backend makes it.
"""
from __future__ import annotations

from typing import Annotated, Literal, Optional, Union

from pydantic import ConfigDict, Field, field_validator
from typestry import features

from schemas.common import ApiModel, BaseResponse
from schemas.handed_on import HandedOn, beside
from schemas.lineup_editor import LineupMoveReq

# Generous bounds on what a desk stages: a week is at most a fortnight (the All-Star break's) and
# a roster a few dozen players.
MAX_DAYS = 14
MAX_STAGED = 40
MAX_DROPPING = 20
MAX_INCOMING = 14


class WeekLeave(ApiModel):
    """A player staged to drop, gone from day `from` (an index into the week's days) on."""
    model_config = ConfigDict(populate_by_name=True)

    id: int
    from_: int = Field(alias="from", ge=0, lt=MAX_DAYS)


class WeekIncoming(ApiModel):
    """A free agent previewed in place of a rostered player: one stretch of a stream lane's chain,
    or an add (`from` the day a scheduled pickup lands, `until` the day the stretch ends, exclusive)."""
    model_config = ConfigDict(populate_by_name=True)

    player: Annotated[features.SourcePlayerIn, HandedOn()] = Field(
        description="The previewed player, as the week's source lists one")
    replaces: int
    from_: Optional[int] = Field(default=None, alias="from", ge=0, lt=MAX_DAYS)
    until: Optional[int] = Field(default=None, ge=0, le=MAX_DAYS)


class WeekAsk(ApiModel):
    """The desk's what-ifs. All empty: the week as ESPN holds it."""
    view_day: Optional[int] = Field(default=None, ge=0, lt=MAX_DAYS,
                                    description="The day the roster column describes; default today")
    mode: Literal["espn", "best"] = Field(default="espn", description="Days ahead as set on ESPN, or the best fit")
    staged: dict[int, dict[int, int]] = Field(default_factory=dict,
                                              description="Per day index: player id -> slot id, staged on that day")
    dropping: list[WeekLeave] = Field(default_factory=list, max_length=MAX_DROPPING)
    incoming: list[WeekIncoming] = Field(default_factory=list, max_length=MAX_INCOMING)
    held: list[int] = Field(default_factory=list, max_length=MAX_DAYS, description="Days autoslot planned whole")

    @field_validator("staged")
    @classmethod
    def _staged_fits(cls, staged: dict[int, dict[int, int]]) -> dict[int, dict[int, int]]:
        if any(day < 0 or day >= MAX_DAYS for day in staged):
            raise ValueError(f"a staged day is an index from 0 to {MAX_DAYS - 1}")
        if any(len(moves) > MAX_STAGED for moves in staged.values()):
            raise ValueError(f"at most {MAX_STAGED} staged moves a day")
        return staged


class TeamWeekData(ApiModel):
    source: Annotated[features.WeekSource, HandedOn()] = Field(description="The week's players and games")
    grid: Annotated[features.WeekGrid, HandedOn()] = Field(description="Every day's lineup, cells and totals")


class TeamWeekResp(BaseResponse):
    data: Optional[TeamWeekData] = None


class TerminalWeekResp(BaseResponse):
    """`data`: the terminal's layout of the week (its days, both sides' totals, each player's cells),
    what `ls` prints."""
    data: Optional[Annotated[features.TeamWeek, HandedOn()]] = None


# The terminal's macros (`@fa:5`, `@worst`, ...), as the shell names them.
MacroName = Literal["fa", "worst", "out", "idle", "bench", "opp"]
# The most `@fa:N` names (the shell's own cap).
MAX_FA = 25


class TerminalMacroResp(BaseResponse):
    """`data`: who the macro names, or why it names nobody (`error`: no day to work on, a lineup that
    can't be read, nobody who can be dropped)."""
    data: Optional[Annotated[features.MacroAnswer, HandedOn("ms")]] = None


# ------------------------------- the terminal's writes ------------------------------- #
# `swap`, `start`, `bench`, `drop`, `add`, `ir`, `auto` and `cancel`, as the shell asks them: planned
# on the server, printed above `Send to ESPN? [y/N]`, and sent only after the y (services/desks/week_desk.py).

TZ_MAX = 64


class OpSwap(ApiModel):
    """Swap two of your players' slots."""
    kind: Literal["swap"]
    a: int = Field(gt=0, description="ESPN player id")
    b: int = Field(gt=0, description="ESPN player id")


class OpOne(ApiModel):
    """Start one of your players, bench him, drop him or put him on IR."""
    kind: Literal["start", "bench", "drop", "ir"]
    p: int = Field(gt=0, description="ESPN player id")


class OpMove(ApiModel):
    """Put one of your players in the open spot named, where `start` takes the first he can play."""
    kind: Literal["move"]
    p: int = Field(gt=0, description="ESPN player id")
    slot: Literal["PG", "SG", "SF", "PF", "C", "G", "F", "SG/SF", "G/F", "PF/C", "F/C", "UT", "BE", "IR"] = Field(
        description="The spot, as the roster shows it")


class OpProtect(ApiModel):
    """The roster lock on one of your players: nothing drops him until it is lifted. ESPN has no part in it."""
    kind: Literal["protect", "unprotect"]
    p: int = Field(gt=0, description="ESPN player id")


class OpAdd(ApiModel):
    """Pick up a free agent, into an open spot or in place of one of your players."""
    kind: Literal["add"]
    fa: int = Field(gt=0, description="The free agent's ESPN player id")
    drop: Optional[int] = Field(default=None, gt=0, description="Who leaves for him; null: an open spot")
    bench: bool = Field(default=True, description=(
        "Scheduled for a day with a full lineup: he joins the bench. False: he starts over a starter with no game, "
        "which the plan then says. A `cv` too old to show who sits leaves it out"))
    claim: Optional[bool] = Field(default=None, description=(
        "Claim him off waivers: a pickup for the day they end, whose plan says what a won claim costs. False: not, and the "
        "answer says where he could be claimed. A `cv` too old to ask for it leaves it out"))


class OpAuto(ApiModel):
    """The best lineup, as the Week desk's autoslot plans it."""
    kind: Literal["auto"]
    week: bool = Field(default=False, description="Every day left in the week; false: the day alone")


class OpCancel(ApiModel):
    """Call off a pickup scheduled for a later day."""
    kind: Literal["cancel"]
    pickup: int = Field(gt=0, description="The scheduled pickup's id")


PlanOp = Annotated[Union[OpSwap, OpOne, OpMove, OpProtect, OpAdd, OpAuto, OpCancel], Field(discriminator="kind")]


class OpChip(ApiModel):
    """Send a move Dime proposed: an AI desk chip that moves players on ESPN (an add / drop, a pickup
    for a later day, a day's lineup), planned on the chip's own day as the terminal's other writes are."""
    kind: Literal["chip"]
    proposal: int = Field(gt=0, description="The chip's proposal_id")
    bench: bool = Field(default=True, description=(
        "As an add's: a pickup for a day with a full lineup joins the bench. False: as Dime proposed it, and the plan "
        "says who sits. A `cv` too old to show who sits leaves it out"))


TerminalOp = Annotated[Union[OpSwap, OpOne, OpMove, OpProtect, OpAdd, OpAuto, OpCancel, OpChip],
                       Field(discriminator="kind")]


class TerminalPlanReq(ApiModel):
    """A write the shell asks to plan."""
    day: Optional[int] = Field(default=None, ge=0, lt=MAX_DAYS,
                               description="The day the prompt is in, by index in the week; default today. "
                                           "A chip is planned on its own day")
    op: TerminalOp
    tz: Optional[str] = Field(default=None, max_length=TZ_MAX,
                              description="IANA time zone for tip times (America/Chicago); default ET")


class LockedPlayer(ApiModel):
    who: Annotated[features.TerminalPlayer, HandedOn()]
    team: Optional[str]


class LockPlan(ApiModel):
    """What the roster lock does, set on a player or lifted, as the shell prints it. The features service has
    no part in it."""
    kind: Literal["protect", "unprotect"]
    team: str = Field(description="The fantasy team's name")
    add: LockedPlayer = Field(description="Whom it is about")
    cancels: list[str] = Field(description="What protecting him calls off, a line each: the pickup of A Free Agent on "
                                           "Thu 12/24")


class KeptLockPlan(LockPlan):
    """A roster lock's plan, kept for its send."""
    id: int = Field(description="Names it to the send")


class KeptWritePlan(ApiModel):
    """What a write does, as the shell prints it, kept for its send."""
    model_config = beside(features.WritePlan)

    id: int = Field(description="Names it to the send")


class TerminalPlanData(ApiModel):
    plan: Union[KeptWritePlan, KeptLockPlan]


class TerminalPlanResp(BaseResponse):
    """`data`: the plan, kept for its send for 15 minutes."""
    data: Optional[TerminalPlanData] = None


class TerminalSent(ApiModel):
    """How a send went: made (`ok`), or not made and why."""
    ok: bool
    message: str
    ms: int = Field(description="How long the send took, in milliseconds")


class TerminalSentResp(BaseResponse):
    data: Optional[TerminalSent] = None


# What the features service answers beside a plan (POST /v1/terminal/plan): the write that makes it,
# which the send makes. Never in a response.


class WriteLineup(ApiModel):
    """Lineup moves on one ESPN day."""
    kind: Literal["lineup"]
    day: int = Field(ge=0, lt=MAX_DAYS)
    scoring_period_id: int = Field(gt=0)
    roster_version: str = Field(min_length=1, max_length=64)
    moves: list[LineupMoveReq] = Field(min_length=1, max_length=30)


class DayLineup(ApiModel):
    """A day's whole lineup: every player's slot, and its moves as the plan printed them."""
    day: int = Field(ge=0, lt=MAX_DAYS)
    scoring_period_id: int = Field(gt=0)
    lineup: list[tuple[int, int]] = Field(min_length=1, max_length=60)
    moves: list[LineupMoveReq] = Field(min_length=1, max_length=30)


class WriteLineups(ApiModel):
    """Several days' lineups, made in turn, soonest first."""
    kind: Literal["lineups"]
    days: list[DayLineup] = Field(min_length=1, max_length=MAX_DAYS)


class WriteTransact(ApiModel):
    """An add, a drop or both, made now on today's board."""
    kind: Literal["transact"]
    add: Optional[int] = Field(default=None, gt=0)
    drop: Optional[int] = Field(default=None, gt=0)
    scoring_period_id: int = Field(gt=0)
    roster_version: str = Field(min_length=1, max_length=64)


class WriteSchedule(ApiModel):
    """A pickup for a later day, made before that day's games."""
    kind: Literal["schedule"]
    add: int = Field(gt=0)
    drop: Optional[int] = Field(default=None, gt=0)
    day: int = Field(ge=0, lt=MAX_DAYS)
    scoring_period_id: int = Field(gt=0)
    start_over_idle: bool = False                # on a full lineup he starts over a starter with no game
    claim_on_waivers: bool = False               # a claim goes in the evening before, if he is still on waivers


class WriteCancel(ApiModel):
    """A pickup still to be made, called off."""
    kind: Literal["cancel"]
    pickup: int = Field(gt=0)


PlanWrite = Annotated[Union[WriteLineup, WriteLineups, WriteTransact, WriteSchedule, WriteCancel],
                      Field(discriminator="kind")]
