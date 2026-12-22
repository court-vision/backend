"""A team's matchup week, worked out on the features service (services/team_week.py): the Week
desk's what-ifs answered with its grid, and the terminal's layout of the week as ESPN holds it."""
from typing import Optional

from fastapi import APIRouter, Body, Depends, Query

from api.deps import OwnedTeamContext, get_owned_team
from core.responses import respond
from schemas.team_week import TeamWeekResp, TerminalWeekResp, WeekAsk
from services import team_week

router = APIRouter(tags=["week"])


@router.post("/teams/{team_id}/week", response_model=TeamWeekResp)
async def post_team_week(
    ask: WeekAsk = Body(default_factory=WeekAsk),
    team: OwnedTeamContext = Depends(get_owned_team),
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
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalWeekResp:
    """
    The terminal's layout of the team's week as ESPN holds it (`TeamWeek`): its days, both sides'
    totals and each player's cells, what `ls` prints in the pane and in `cv`. A time zone that
    isn't one is a 400 TZ_INVALID.
    """
    return respond(await team_week.terminal_week(team, tz))
