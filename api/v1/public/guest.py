"""
Becoming a guest: a public ESPN league, looked at without an account (services/accounts/guests.py). Anybody may
call these, and each reads ESPN, so a visitor gets a few a minute and enough a day for a shared address.
"""

from fastapi import APIRouter, Path, Request, Response

from core import guests as guest_key
from core import visitors
from core.rate_limit import limiter
from schemas.common import ApiStatus
from schemas.guest import GuestLeagueResp, GuestStartReq, GuestStartResp
from services.accounts import guests
from services.measures import signup_steps

router = APIRouter(prefix="/guest", tags=["guest"])

LOOK_RATE_LIMIT = "10/minute;200/day"
START_RATE_LIMIT = "5/minute;50/day"


@router.get("/leagues/{league_id}", response_model=GuestLeagueResp, summary="The teams of a public ESPN league")
@limiter.limit(LOOK_RATE_LIMIT)
async def look_at_league(
    request: Request, league_id: int = Path(gt=0, le=2**31 - 1, description="The league's number at ESPN"),
) -> GuestLeagueResp:
    """The league's name and its teams, for a visitor to say which is theirs. Nothing is stored.

    403 GUEST_LEAGUE_PRIVATE: ESPN shows the league to its members only. 404 GUEST_LEAGUE_NOT_FOUND: ESPN
    has no such league this season."""
    guest_key.mark()
    data = await guests.look(league_id)
    return GuestLeagueResp(status=ApiStatus.SUCCESS, message=f"{len(data.teams)} teams", data=data)


@router.post("", response_model=GuestStartResp, summary="Look at a team without an account")
@limiter.limit(START_RATE_LIMIT)
async def start_guest(request: Request, response: Response, req: GuestStartReq) -> GuestStartResp:
    """The team, readable on Home, Week and Team with the key this answers with."""
    guest_key.mark()
    data = await guests.start(req.league_id, req.espn_team_id)
    signup_steps.guest_started(visitors.code_of(request))
    response.headers["Cache-Control"] = "no-store"
    return GuestStartResp(status=ApiStatus.SUCCESS, message="Your team is ready", data=data)
