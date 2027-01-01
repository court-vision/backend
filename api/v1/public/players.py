from typing import Optional
from datetime import date
from fastapi import APIRouter, Query, Request, Path
from schemas.player import PlayerStatsResp, PlayerPercentilesResp, PlayerStatusResp, PlayerOwnershipResp
from schemas.players_list import PlayersListResp
from schemas.player_games import PlayerGamesResp
from schemas.player_lines import SeasonPlayersResp
from schemas.player_trends import PlayerTrendsResp
from schemas.market import PlayerProjectionResp, SeasonKey
from schemas.player_profiles import PlayerProfileResp, PlayerSearchResp
from schemas.news import NewsItemResp, NewsListData, NewsListResp
from schemas.common import ApiStatus
from services.nba import news_service
from services.nba.public_market_service import PublicMarketService
from services.nba.player_profile_service import PlayerProfileService
from services.nba.player_service import PlayerService, percentile_pool_window
from services.nba.players_list_service import PlayersListService
from services.nba.player_games_service import PlayerGamesService
from services.nba.season_players_service import SeasonPlayersService
from services.nba.trends_service import TrendsService
from services.nba.ownership_service import OwnershipService
from core import public_read_cache as caches
from core.http_cache import serve_cached_envelope
from core.rate_limit import limiter, PUBLIC_RATE_LIMIT
from core.settings import settings
from cv_core.db.models.nba.player_injuries import CURRENT_REPORT_MAX_AGE_DAYS
from core.responses import respond

router = APIRouter(prefix="/players", tags=["Players"])


@router.get(
    "/search",
    response_model=PlayerSearchResp,
    summary="Search the player directory",
    description=(
        "Search the NBA player dimension rather than season statistics. Results include mapped rookies "
        "and players without games, with NBA/ESPN identities and profile freshness timestamps."
    ),
    responses={
        200: {"description": "Players retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def search_players(
    request: Request,
    q: str = Query(
        ...,
        min_length=1,
        max_length=100,
        pattern=r".*\S.*",
        description="Player name, NBA ID, or ESPN ID",
    ),
    limit: int = Query(10, ge=1, le=50, description="Maximum results"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
) -> PlayerSearchResp:
    return respond(await PlayerProfileService.search_players(q=q, limit=limit, offset=offset))


@router.get(
    "/{player_id}/profile",
    response_model=PlayerProfileResp,
    summary="Get a player's profile",
    description=(
        "Return NBA/ESPN identity fields and the latest biographical profile snapshot. "
        "A known player whose profile has not been ingested returns data with profile=null."
    ),
    responses={
        200: {"description": "Player profile retrieved successfully"},
        404: {"description": "Player not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_profile(
    request: Request,
    player_id: int = Path(..., gt=0, description="NBA player ID"),
) -> PlayerProfileResp:
    return await serve_cached_envelope(
        request, caches.PLAYER_PROFILE, caches.key(player_id),
        lambda: PlayerProfileService.get_profile(player_id=player_id),
    )


@router.get(
    "/{player_id}/projection",
    response_model=PlayerProjectionResp,
    summary="Get a player's ESPN preseason projection",
    description=(
        "Projected games and per-game statistics from the latest ESPN projection snapshot "
        "in the requested season. Shooting rates are recomputed from makes/attempts on a 0–1 scale. "
        "Missing measurements remain null. A known player without a projection returns success "
        "with data=null; an unknown NBA player ID returns 404."
    ),
    responses={404: {"description": "Player not found"}, 429: {"description": "Rate limit exceeded"}},
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_projection(
    request: Request,
    player_id: int = Path(..., gt=0, description="NBA player ID"),
    season: Optional[SeasonKey] = Query(None, description="NBA season; defaults to the configured active season"),
    as_of: Optional[date] = Query(None, description="Latest snapshot on or before this date; omit for latest"),
) -> PlayerProjectionResp:
    # The service reads an omitted season as the active one; so does the key.
    return await serve_cached_envelope(
        request, caches.PLAYER_PROJECTION, caches.key(player_id, season or settings.nba_season, as_of),
        lambda: PublicMarketService.get_projection(player_id=player_id, season=season, as_of=as_of),
    )


@router.get(
    "/",
    response_model=PlayersListResp,
    summary="List players",
    description="List NBA players with optional filters for team, position, games played, and name search.",
    responses={
        200: {"description": "Players retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def list_players(
    request: Request,
    team: Optional[str] = Query(None, description="Filter by team abbreviation (e.g., LAL)"),
    position: Optional[str] = Query(None, description="Filter by position (G, F, C)"),
    min_games: Optional[int] = Query(None, ge=1, description="Minimum games played"),
    name: Optional[str] = Query(None, description="Search by player name"),
    limit: int = Query(50, ge=1, le=100, description="Maximum results"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
) -> PlayersListResp:
    """List players with optional filters."""
    return respond(await PlayersListService.list_players(
        team=team,
        position=position,
        min_games=min_games,
        name=name,
        limit=limit,
        offset=offset,
    ))


@router.get(
    "/season",
    response_model=SeasonPlayersResp,
    summary="Get every player's season averages",
    description="Returns every NBA player with a game this season: his team, his averages a game and whether he is hurt, in one answer. Before opening night it is last season's.",
    responses={
        200: {"description": "Averages retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_season_players(request: Request) -> SeasonPlayersResp:
    """Every player's averages a game this season."""
    return await serve_cached_envelope(request, caches.PLAYERS_SEASON, caches.key(), SeasonPlayersService.everyone)


@router.get(
    "/stats",
    response_model=PlayerStatsResp,
    summary="Get player statistics",
    description="Retrieve detailed statistics for a player by ID or name/team combination. "
    "Use the `window` parameter to get averages over a specific game window.",
    responses={
        200: {"description": "Player stats retrieved successfully"},
        400: {"description": "No player identifier given"},
        404: {"description": "Player not found, or no game stats for the player"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_stats_by_query(
    request: Request,
    espn_id: Optional[int] = Query(None, description="ESPN player ID; takes precedence over player_id"),
    player_id: Optional[int] = Query(None, description="NBA player ID (distinct from espn_id)"),
    name: Optional[str] = Query(None, description="Player name (used for public/roster lookup)"),
    team: Optional[str] = Query(None, description="Player team abbreviation (used with name)"),
    window: str = Query("season", description="Stat window for averages: 'season' for full season, or 'lN' for last N games (e.g. l5, l10, l15)", pattern="^(season|l[1-9][0-9]?)$"),
) -> PlayerStatsResp:
    """
    Get player stats by ID or by name/team combination.

    Lookup priority:
    1. espn_id - ESPN player ID
    2. player_id - NBA player ID
    3. name + team - Name-based lookup (for public queries)

    The `window` parameter controls which games are used to compute averages:
    - `season` (default): Full season averages
    - `lN`: Last N games (e.g. l5, l10, l15, l20, l30)

    Game logs are always returned in full regardless of window.
    Advanced stats (net rating, usage, PIE, etc.) are always season-level.
    """
    # Keyed on the raw inputs: lookup precedence and name/team normalisation stay the service's.
    return await serve_cached_envelope(
        request, caches.PLAYER_STATS, caches.key(espn_id, player_id, name, team, window),
        lambda: PlayerService.get_player_stats(espn_id=espn_id, player_id=player_id, name=name, team=team, window=window),
    )


@router.get(
    "/{player_id}/games",
    response_model=PlayerGamesResp,
    summary="Get player game log",
    description="Retrieve the recent game log for a player showing box scores for each game.",
    responses={
        200: {"description": "Game log retrieved successfully"},
        404: {"description": "Player not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_games(
    request: Request,
    player_id: int = Path(..., description="NBA player ID"),
    limit: int = Query(10, ge=1, le=50, description="Number of games to return"),
) -> PlayerGamesResp:
    """Get game log for a player."""
    return respond(await PlayerGamesService.get_player_games(player_id=player_id, limit=limit))


@router.get(
    "/{player_id}/trends",
    response_model=PlayerTrendsResp,
    summary="Get player trends",
    description="Retrieve trend data for a player including performance over different periods and ownership changes.",
    responses={
        200: {"description": "Trends retrieved successfully"},
        404: {"description": "Player not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_trends(
    request: Request,
    player_id: int = Path(..., description="NBA player ID"),
) -> PlayerTrendsResp:
    """Get trend data for a player."""
    return await serve_cached_envelope(
        request, caches.PLAYER_TRENDS, caches.key(player_id),
        lambda: TrendsService.get_player_trends(player_id=player_id),
    )


@router.get(
    "/{player_id}/percentiles",
    response_model=PlayerPercentilesResp,
    summary="Get player percentile ranks",
    description="Get percentile ranks for a player's stats compared to all qualifying players.",
    responses={
        200: {"description": "Percentiles calculated successfully"},
        404: {"description": "Player not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_percentiles(
    request: Request,
    player_id: int = Path(..., description="NBA player ID"),
    min_games: int = Query(20, ge=1, description="Minimum games played to qualify"),
) -> PlayerPercentilesResp:
    """Get percentile ranks for a player's stats vs the league."""
    # The body is read off the league pool, held for one ten-minute window.
    # Keyed by that window and never held by a client past its end, an entry
    # dies with its pool: otherwise one built from a pool about to be replaced
    # would live the full five-minute TTL after it, fifteen minutes behind a
    # pipeline write instead of ten. The service reads the window after this,
    # so its pool is this window's or a later, fresher one.
    window, seconds_left = percentile_pool_window()
    return await serve_cached_envelope(
        request, caches.PLAYER_PERCENTILES, caches.key(player_id, min_games, window),
        lambda: PlayerService.get_player_percentiles(player_id=player_id, min_games=min_games),
        max_age=seconds_left,
    )


@router.get(
    "/{player_id}/status",
    response_model=PlayerStatusResp,
    summary="Get player injury status",
    description=(
        "Get a player's current injury status. Only reports from the last "
        f"{CURRENT_REPORT_MAX_AGE_DAYS} days count; a player whose latest report "
        "is older has no current status and `data` is null."
    ),
    responses={
        200: {"description": "Player status retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_status(
    request: Request,
    player_id: int = Path(..., description="NBA player ID"),
) -> PlayerStatusResp:
    """Get a player's current injury status."""
    return respond(await PlayerService.get_player_status(player_id=player_id))


@router.get(
    "/{player_id}/news",
    response_model=NewsListResp,
    summary="Get player news",
    description=(
        "The news items about a player, newest first, from ESPN's injury notes and player news, Rotowire "
        "and RealGM: source, time, headline, blurb, attribution and link."
    ),
    responses={
        200: {"description": "Player news retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_news(
    request: Request,
    player_id: int = Path(..., description="NBA player ID"),
    days: int = Query(7, ge=1, le=30, description="How far back"),
    limit: int = Query(20, ge=1, le=50),
) -> NewsListResp:
    """The player's news, newest first."""
    items = await news_service.player_news(player_id, days=days, limit=limit)
    return respond(NewsListResp(
        status=ApiStatus.SUCCESS,
        message=f"{len(items)} item(s)",
        data=NewsListData(items=[NewsItemResp(**i.view()) for i in items]),
    ))


@router.get(
    "/{player_id}/ownership",
    response_model=PlayerOwnershipResp,
    summary="Get player ownership",
    description=(
        "Get the current fantasy ownership percentage for a player, its change over the last `days`, "
        "and every day's reading of this season."
    ),
    responses={
        200: {"description": "Ownership data retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_player_ownership(
    request: Request,
    player_id: int = Path(..., description="NBA player ID"),
    days: int = Query(14, ge=1, le=30, description="Lookback window in days for trend comparison"),
) -> PlayerOwnershipResp:
    """Get a player's current ownership percentage and this season's readings."""
    return respond(await OwnershipService.get_player_ownership(player_id=player_id, days=days))
