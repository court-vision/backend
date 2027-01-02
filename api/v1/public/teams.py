"""
Public API routes for team information.
"""

from fastapi import APIRouter, Request, Path, Query
from schemas.player_lines import TeamLinesResp
from schemas.teams import TeamScheduleResp, NBATeamsResp, NBATeamStatsResp, NBATeamRosterResp, NBATeamLiveGameResp
from services.nba.team_schedule_service import TeamScheduleService
from services.nba.nba_team_stats_service import NBATeamStatsService
from services.nba.nba_team_roster_service import NBATeamRosterService
from services.nba.nba_team_live_game_service import NBATeamLiveGameService
from services.nba.team_lines_service import TeamLinesService
from core import public_read_cache as caches
from core.http_cache import serve_cached_envelope
from cv_core.nba_calendar import nba_date_et
from core.responses import respond
from core.rate_limit import limiter, PUBLIC_RATE_LIMIT

router = APIRouter(prefix="/teams", tags=["Teams"])


@router.get(
    "/",
    response_model=NBATeamsResp,
    summary="Get every team's season stats",
    description="Returns the latest season-to-date statistics of all NBA teams in one answer, for records, standings and league ranks.",
    responses={
        200: {"description": "Stats retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_nba_teams(request: Request) -> NBATeamsResp:
    """Get season stats for every team."""
    return await serve_cached_envelope(request, caches.TEAMS, caches.key(), NBATeamStatsService.get_all_team_stats)


@router.get(
    "/{team_abbrev}/schedule",
    response_model=TeamScheduleResp,
    summary="Get team schedule",
    description="Returns the schedule for an NBA team including upcoming and past games.",
    responses={
        200: {"description": "Schedule retrieved successfully"},
        404: {"description": "Team not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_team_schedule(
    request: Request,
    team_abbrev: str = Path(..., description="Team abbreviation (e.g., LAL, BOS, GSW)"),
    upcoming: bool = Query(False, description="Only return future games"),
    limit: int = Query(20, ge=1, le=200, description="Maximum number of games to return"),
) -> TeamScheduleResp:
    """Get schedule for a team."""
    # The service upper-cases the abbreviation before anything else reads it.
    # An upcoming list starts at today's NBA date, so a new date is a new entry.
    return await serve_cached_envelope(
        request, caches.TEAM_SCHEDULE,
        caches.key(team_abbrev.upper(), upcoming, limit, nba_date_et() if upcoming else None),
        lambda: TeamScheduleService.get_team_schedule(
            team_abbrev=team_abbrev,
            upcoming=upcoming,
            limit=limit,
        ),
    )


@router.get(
    "/{team_abbrev}/stats",
    response_model=NBATeamStatsResp,
    summary="Get team season stats",
    description="Returns the latest season-to-date statistics for an NBA team.",
    responses={
        200: {"description": "Stats retrieved successfully"},
        404: {"description": "Team not found or no stats available"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_team_stats(
    request: Request,
    team_abbrev: str = Path(..., description="Team abbreviation (e.g., LAL, BOS, GSW)"),
) -> NBATeamStatsResp:
    """Get season stats for a team."""
    return await serve_cached_envelope(
        request, caches.TEAM_STATS, caches.key(team_abbrev.upper()),
        lambda: NBATeamStatsService.get_team_stats(team_abbrev=team_abbrev),
    )


@router.get(
    "/{team_abbrev}/roster",
    response_model=NBATeamRosterResp,
    summary="Get team roster",
    description="Returns players with last known season-stat team assignments, per-game averages, and injury status. Each player's latest row is used, including inactive players. The response reports the season served; before opening night this may be the previous season. This is not an authoritative current roster feed.",
    responses={
        200: {"description": "Roster retrieved successfully"},
        404: {"description": "Team not found or no data available"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_team_roster(
    request: Request,
    team_abbrev: str = Path(..., description="Team abbreviation (e.g., LAL, BOS, GSW)"),
) -> NBATeamRosterResp:
    """Get active roster for a team."""
    return await serve_cached_envelope(
        request, caches.TEAM_ROSTER, caches.key(team_abbrev.upper()),
        lambda: NBATeamRosterService.get_team_roster(team_abbrev=team_abbrev),
    )


@router.get(
    "/{team_abbrev}/lines",
    response_model=TeamLinesResp,
    summary="Get every player's games for a team this season",
    description="Returns each player's box score line in each of the team's games this season, for averages over any days of it. A traded player has only the games he played for this team.",
    responses={
        200: {"description": "Lines retrieved successfully"},
        404: {"description": "Team not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_team_lines(
    request: Request,
    team_abbrev: str = Path(..., description="Team abbreviation (e.g., LAL, BOS, GSW)"),
) -> TeamLinesResp:
    """Get every line of a team's players this season."""
    return await serve_cached_envelope(
        request, caches.TEAM_LINES, caches.key(team_abbrev.upper()),
        lambda: TeamLinesService.of_team(team_abbrev),
    )


@router.get(
    "/{team_abbrev}/live-game",
    response_model=NBATeamLiveGameResp,
    summary="Get team live/upcoming game",
    description="Returns the live, most recent, or next upcoming game for an NBA team.",
    responses={
        200: {"description": "Game data retrieved successfully"},
        404: {"description": "Team not found or no games available"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_team_live_game(
    request: Request,
    team_abbrev: str = Path(..., description="Team abbreviation (e.g., LAL, BOS, GSW)"),
) -> NBATeamLiveGameResp:
    """Get live or upcoming game for a team."""
    return respond(await NBATeamLiveGameService.get_live_game(team_abbrev=team_abbrev))
