"""A team's matchup week, worked out on the features service (services/desks/team_week.py): the Week
desk's what-ifs answered with its grid, the terminal's layout of the week as ESPN holds it, who the
terminal's macros name on it, and the terminal's writes, planned and then sent (services/desks/week_desk.py)."""
from typing import Annotated, Optional

from fastapi import APIRouter, Body, Depends, Path, Query

from api.deps import OwnedTeamContext, get_owned_team, get_team_of_any_sport
from core.responses import respond
from schemas.common import BaseResponse
from schemas.team_week import (
    MAX_DAYS,
    MAX_FA,
    MacroName,
    TeamWeekResp,
    TerminalMacroResp,
    TerminalPlanReq,
    TerminalPlanResp,
    TerminalSentResp,
    TerminalWeekResp,
    WeekAsk,
)
from services.desks import team_week, week_desk

router = APIRouter(tags=["week"])


@router.post("/teams/{team_id}/week", response_model=TeamWeekResp)
async def post_team_week(
    ask: WeekAsk = Body(default_factory=WeekAsk),
    team: OwnedTeamContext = Depends(get_team_of_any_sport),
) -> TeamWeekResp:
    """
    The team's matchup week with the desk's what-ifs (staged moves and drops, a previewed add or
    lane chain, the lineup mode, the day on view, days autoslot planned): the week's players and
    games (`source`) and every day's lineup, cells and totals (`grid`).

    Reads the provider's matchup once (its days and tonight's box scores), ESPN's board for each
    day it will answer for and our verdicts, and has the features service work the week out. An
    empty body is the week as ESPN holds it. An ask that names a day the week doesn't have is a
    400 WEEK_BAD_ASK; a team with no matchup now answers with no data.
    """
    return respond(await team_week.week(team, ask))


@router.get("/terminal/{team_id}/week", response_model=TerminalWeekResp)
async def get_terminal_week(
    tz: Optional[str] = Query(
        default=None, max_length=64,
        description="IANA time zone for tip times (America/Chicago); default ET",
    ),
    market: bool = Query(default=False, description="Also name the free agents the market lists for the week"),
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalWeekResp:
    """
    The terminal's layout of the team's week as ESPN holds it (`TeamWeek`): its days, both sides'
    totals and each player's cells, what `ls` prints in the pane and in `cv`. With `market`, the
    free agents the market lists for the week are among its players (`marketReady`), for an `add`
    to name; they are the market's search, kept for five minutes. A time zone that isn't one is a
    400 TZ_INVALID.
    """
    return respond(await team_week.terminal_week(team, tz, market=market))


@router.get("/terminal/{team_id}/macros/{name}", response_model=TerminalMacroResp)
async def get_terminal_macro(
    name: MacroName = Path(description="The macro: fa, worst, out, idle, bench or opp"),
    day: Optional[int] = Query(default=None, ge=0, lt=MAX_DAYS,
                               description="The day the prompt is in, by index in the week; default today"),
    n: Optional[int] = Query(default=None, ge=1, le=MAX_FA, description="How many `@fa` names; default 10"),
    tz: Optional[str] = Query(
        default=None, max_length=64,
        description="IANA time zone for tip times (America/Chicago); default ET",
    ),
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalMacroResp:
    """
    Who one of the terminal's macros names on the team's week as ESPN holds it, each with a note:
    the best free agents by what each adds to the week (`fa`, from `day` when a pickup can be
    scheduled for it), the cheapest player who can be dropped now (`worst`), your players ruled out
    (`out`), starters with no game (`idle`) and bench players with one (`bench`) on the day, and the
    opponent's roster (`opp`). A macro that names nobody says why (`error`). Reads today's lineup
    from ESPN again; `fa` reads the market's search, kept for five minutes. A day the week doesn't
    have is a 400 WEEK_BAD_ASK, a time zone that isn't one a 400 TZ_INVALID.
    """
    return respond(await week_desk.terminal_macro(team, name, day=day, n=n, tz=tz))


# Plan ids are whole numbers below 2**53, which the shell's JSON carries exactly.
PlanId = Annotated[int, Path(gt=0, lt=2 ** 53, description="The plan's id, from its plan")]


@router.post("/terminal/{team_id}/plans", response_model=TerminalPlanResp)
async def post_terminal_plan(
    ask: TerminalPlanReq,
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalPlanResp:
    """
    What one of the terminal's writes would do on the team's week as ESPN holds it, as the shell
    prints it above `Send to ESPN? [y/N]`: `swap` two players' slots, `start` or `bench` one on
    the day, `drop` one, `add` a free agent (for an open spot or in place of one of yours; on a
    later day the prompt is in, a pickup scheduled for that day), `ir` an injured player to an IR
    spot, `auto` the best lineup for the day or for every day left in the week, `cancel` a pickup
    still to be made. Nothing is sent: the plan is kept for 15 minutes under its `id` for the
    send. Reads today's lineup from ESPN again; `add` reads the market's search too. A write the week can't take is a 400 TERMINAL_PLAN_REFUSED
    with the reason as the message; a day the week doesn't have a 400 WEEK_BAD_ASK, a time zone
    that isn't one a 400 TZ_INVALID.
    """
    return respond(await week_desk.terminal_plan(team, ask))


@router.post("/terminal/{team_id}/plans/{plan_id}/send", response_model=TerminalSentResp)
async def post_terminal_send(
    plan_id: PlanId,
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalSentResp:
    """
    Send a plan to ESPN, once. Its write is planned again on the week read now and made only when
    it comes out the same (a lineup that moved since sends nothing), through the Week desk's own
    write paths. Whether it was made is `ok`, with the sentence the shell prints: a refusal,
    ESPN's or ours, is `ok` false, never an error status. A plan that is gone (expired, sent,
    forgotten, or not yours) is a 404 TERMINAL_PLAN_GONE.
    """
    return respond(await week_desk.terminal_send(team, plan_id))


@router.delete("/terminal/{team_id}/plans/{plan_id}", response_model=BaseResponse)
async def delete_terminal_plan(
    plan_id: PlanId,
    team: OwnedTeamContext = Depends(get_owned_team),
) -> BaseResponse:
    """Let go of a plan that won't be sent. The same answer whether it was kept or not."""
    return respond(await week_desk.terminal_forget(team, plan_id))
