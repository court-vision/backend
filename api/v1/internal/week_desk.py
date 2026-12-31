"""The Week desk (services/desks/week_desk.py): each press answered with everything the desk draws, and the
free agents weighed against the week it leaves."""
from fastapi import APIRouter, Body, Depends

from api.deps import OwnedTeamContext, get_team_of_any_sport
from core.responses import respond
from schemas.week_desk import WeekDeskMarketReq, WeekDeskMarketResp, WeekDeskReq, WeekDeskResp
from services.desks import week_desk

router = APIRouter(prefix="/teams", tags=["week"])


@router.post("/{team_id}/desk", response_model=WeekDeskResp)
async def post_week_desk(
    ask: WeekDeskReq = Body(default_factory=WeekDeskReq),
    team: OwnedTeamContext = Depends(get_team_of_any_sport),
) -> WeekDeskResp:
    """
    The Week desk after a press. The browser sends what the user has chosen (`choices`), the press
    (`act`) and what is on screen (`look`); the answer (`desk`) is the choices the press leaves and
    everything to draw: the week's grid and totals, every move still open and what it does, the
    tray, the stream lanes, the race. Nothing is sent to ESPN.

    `read` says how much of the week to read again: `kept` works on the week last read (a press),
    `live` reads tonight's box scores, `lineup` today's board too, `all` everything. A week not read
    in the last quarter hour, or before a move was sent, is read whole whatever `read` says.
    `period` is another week: a finished one, read-only, or a later one, whose lineups can be set. An
    ask that names a day the week doesn't have is a 400 WEEK_BAD_ASK; a team with no matchup now
    answers with no data.
    """
    return respond(await week_desk.desk(team, ask))


@router.post("/{team_id}/desk/market", response_model=WeekDeskMarketResp)
async def post_week_desk_market(
    ask: WeekDeskMarketReq = Body(default_factory=WeekDeskMarketReq),
    team: OwnedTeamContext = Depends(get_team_of_any_sport),
) -> WeekDeskMarketResp:
    """
    The free agents weighed against the week as the user has it staged: everyone by what he adds to
    the week or to a day (`ask`: `week`, `day`), one free agent against everyone he could replace
    (`drops`), or everyone who could take a roster player's place (`replace`). The search behind the
    list is kept for five minutes, or until a move is sent.
    """
    return respond(await week_desk.market(team, ask))
