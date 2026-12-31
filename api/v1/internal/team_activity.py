"""
A saved team's activity log: what was done on the team, and by what (the desk, auto-lineup,
late scratches, daily actions, scheduled pickups, stream lanes, Dime, the alert emails),
newest first. Clerk-authenticated; ownership via `get_owned_team`. It reads rows Court Vision
already stores (services/desks/team_activity_service.py) and asks a provider only for `espn`: the
moves made on ESPN itself, off ESPN's own transaction list.
"""

from fastapi import APIRouter, Depends, Query

from api.deps import OwnedTeamContext, get_team_of_any_sport
from core.responses import respond
from schemas.team_activity import TeamActivityResp
from services.desks.team_activity_service import DEFAULT_DAYS, DEFAULT_LIMIT, MAX_DAYS, MAX_LIMIT, TeamActivityService

router = APIRouter(prefix="/teams", tags=["team activity"])


@router.get("/{team_id}/activity", response_model=TeamActivityResp)
async def team_activity(
    days: int = Query(DEFAULT_DAYS, ge=1, le=MAX_DAYS, description="How far back to read"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="At most this many entries, the newest"),
    espn: bool = Query(False, description="Also list the moves made on ESPN itself (reads ESPN's transaction "
                                          "list; `espn_read` says whether it could be read)"),
    team: OwnedTeamContext = Depends(get_team_of_any_sport),
) -> TeamActivityResp:
    """The team's log, newest first: each entry says what did it (`by`), what it is (`kind`)
    and carries that row: a roster write with its moves, a settled pickup, a lane's event,
    one of Dime's check-ins, a lineup alert email or, with `espn`, a move made on ESPN itself."""
    return respond(await TeamActivityService.for_team(team, days=days, limit=limit, espn=espn))
