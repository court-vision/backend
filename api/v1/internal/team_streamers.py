"""
Streaming picks for a saved team, and free agents' recent averages under its league's scoring.
Clerk-authenticated; ownership via `get_owned_team`; the league and its credentials are hydrated
here, at the provider boundary, never sent in the body.
"""

from fastapi import APIRouter, Depends, Query

from api.deps import OwnedTeamContext, get_owned_team, load_owned_league_info
from cv_core.errors import AppError
from core.responses import respond
from schemas.player_lines import WINDOW_PATTERN, PlayerLinesResp
from schemas.streamer import StreamerFindReq, StreamerResp
from services.nba.player_lines_service import MAX_PLAYERS, PlayerLinesService
from services.numbers.streamer_service import StreamerService

router = APIRouter(prefix="/teams", tags=["Streamers"])


@router.post("/{team_id}/streamers/find", response_model=StreamerResp)
async def find_team_streamers(req: StreamerFindReq, team: OwnedTeamContext = Depends(get_owned_team)) -> StreamerResp:
    """
    Rank the free agents this team could pick up for the week it is (or will be)
    playing.

    Each candidate says whether the pickup is immediate (`acquisition_status:
    free_agent`) or a waiver claim (`waivers`, clearing on `waivers_until`).
    Before opening night the picks are for week 1 (`upcoming: true`). A 200
    with `data: null` means there is no matchup on the calendar.
    """
    league_info = await load_owned_league_info(team)
    return respond(await StreamerService.find_streamers(
        league_info=league_info,
        fa_count=req.fa_count,
        exclude_injured=req.exclude_injured,
        b2b_only=req.b2b_only,
        mode=req.mode,
        target_day=req.target_day,
        avg_days=req.avg_days,
        team_id=team.team_id,
    ))


@router.get("/{team_id}/player-lines", response_model=PlayerLinesResp)
async def get_player_lines(
    window: str = Query("season", pattern=WINDOW_PATTERN,
                        description="'season', or 'lN' for each player's last N games (l1 to l99)"),
    nba_ids: list[int] = Query(default=[], description=f"NBA player ids (at most {MAX_PLAYERS})"),
    team: OwnedTeamContext = Depends(get_owned_team),
) -> PlayerLinesResp:
    """
    These players' averages a game over the season or their last N games, with fantasy points under
    the team's league (null in a category league): the stats the Week desk's market shows beside its
    free agents.

    A window counts games, not days. A player with no game this season has no line; before the
    season's first game every line is last season's (`season`). Never reads ESPN.
    """
    if len(nba_ids) > MAX_PLAYERS:
        raise AppError("PLAYER_LINES_TOO_MANY_PLAYERS", f"At most {MAX_PLAYERS} players", status_code=422)
    return respond(await PlayerLinesService.for_team(team.team_id, nba_ids, window))
