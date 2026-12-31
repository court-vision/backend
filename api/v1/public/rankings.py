"""
GET /v1/rankings/ — the public read path, and the endpoint most exposed to
aggregate load.

Responses are cached as rendered bytes (core/cache.py). The measurements in
docs/PRODUCTION_READINESS.md item 1 put the SQL at 40% of server-side work and
the pydantic build plus serialisation at 60%, so caching the query result would
have left most of the cost in place; caching the body removes all of it. The
data behind it changes once a day, after the post-game pipelines run.
"""

from typing import Literal, Optional
from datetime import date

from fastapi import APIRouter, HTTPException, Path, Query, Request

from core import public_read_cache
from core.cache import ResponseCache
from core.http_cache import render_envelope, serve_cached, serve_cached_envelope
from core.rate_limit import PUBLIC_RATE_LIMIT, limiter
from core.responses import respond
from core.settings import settings
from schemas.live_rankings import LivePlayerRankResp, LiveRankingsResp
from schemas.rankings import RankingsResp, RollingWindow
from schemas.market import (
    ESPNMarketMovementResp,
    ESPNMarketResp,
    MarketMovementDirection,
    MarketSort,
    SeasonKey,
)
from services.nba.live_rankings_service import LiveRankingsService
from services.nba.public_market_service import PublicMarketService
from services.nba.rankings_service import RankingsService
from services.scoring.category_rank import RANKABLE_KEYS

router = APIRouter(prefix="/rankings", tags=["Rankings"])


@router.get(
    "/espn/movement",
    response_model=ESPNMarketMovementResp,
    summary="Compare ESPN draft-market snapshots",
    description=(
        "Compare the union of players in two independently resolved ESPN market snapshots. "
        "Each selector uses the newest snapshot on or before its date. Positive rank and ADP "
        "changes mean an earlier, improved position; positive auction changes mean an increase. "
        "Entrants, exits, and missing measurements remain null instead of becoming zero. If the "
        "selectors cannot resolve two distinct snapshots, the response is a successful empty collection."
    ),
    responses={
        422: {"description": "Invalid date order, metric, direction, or pagination"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_espn_market_movement(
    request: Request,
    from_as_of: date = Query(..., description="Resolve the before snapshot on or before this date"),
    to_as_of: date = Query(..., description="Resolve the after snapshot on or before this date"),
    season: Optional[SeasonKey] = Query(None, description="NBA season; defaults to the configured active season"),
    name: Optional[str] = Query(None, min_length=1, max_length=100, description="Case- and accent-insensitive name search"),
    metric: MarketSort = Query("rank", description="Metric used to filter and order movement"),
    direction: MarketMovementDirection = Query("both", description="Return risers, fallers, or both"),
    limit: int = Query(50, ge=1, le=100, description="Maximum results"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
) -> ESPNMarketMovementResp:
    if from_as_of >= to_as_of:
        raise HTTPException(status_code=422, detail="from_as_of must be before to_as_of")
    return respond(await PublicMarketService.get_market_movement(
        from_as_of=from_as_of,
        to_as_of=to_as_of,
        season=season,
        name=name,
        metric=metric,
        direction=direction,
        limit=limit,
        offset=offset,
    ))


@router.get(
    "/espn",
    response_model=ESPNMarketResp,
    summary="Get ESPN draft rankings and market values",
    description=(
        "ESPN editorial draft ranks, ADP, auction values, position eligibility, and injury status. "
        "These are preseason market snapshots, separate from Court Vision performance rankings. "
        "Includes mapped players without game stats. Missing values are null and sort last; "
        "ties sort by NBA player ID. `as_of` selects the newest snapshot on or before that date. "
        "An unavailable snapshot returns an empty success response; there is no cross-season fallback."
    ),
    responses={429: {"description": "Rate limit exceeded"}},
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_espn_rankings(
    request: Request,
    season: Optional[SeasonKey] = Query(None, description="NBA season, e.g. 2026-27; defaults to the configured active season"),
    as_of: Optional[date] = Query(None, description="Latest snapshot on or before this date; omit for latest"),
    name: Optional[str] = Query(None, min_length=1, max_length=100, description="Case- and accent-insensitive name search"),
    sort_by: MarketSort = Query("rank", description="rank/adp ascend; auction values descend; nulls last"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> ESPNMarketResp:
    return respond(await PublicMarketService.get_market(
        season=season, as_of=as_of, name=name, sort_by=sort_by, limit=limit, offset=offset,
    ))


@router.get(
    "/live",
    response_model=LiveRankingsResp,
    summary="Get Court Vision's live rest-of-season rankings",
    description=(
        "Court Vision's two standard rest-of-season boards as stored this morning: ESPN default points "
        "(`points`) and standard 9-cat (`categories`). Each player carries his rank and per-game value on "
        "both, the places he gained since the previous stored board (`move_1d`) and since the board of a "
        "week ago (`move_7d`), and ESPN's own draft rank that day. `compared` names the two earlier boards; "
        "a move against a board that does not exist is null, never zero. The boards are rebuilt once a "
        "morning from box scores and availability, and price each player from that day to the end of the "
        "season; `GET /v1/rankings/` ranks what players have scored so far. Before the first board of a "
        "season is stored the response is a successful empty one.\n\n"
        "Responses are cached briefly and carry an `ETag`; a conditional request with `If-None-Match` is "
        "answered 304."
    ),
    responses={
        304: {"description": "Not modified — the client's `If-None-Match` matches the current response"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_live_rankings(request: Request):
    key = public_read_cache.key("board")
    if not public_read_cache.LIVE_RANKINGS.enabled:
        return respond(await LiveRankingsService.get_board())

    async def render() -> bytes:
        # About 200 KB of JSON: serialised off the event loop, as the rankings body is.
        return await render_envelope("rankings.live.serialize", await LiveRankingsService.get_board())

    return await serve_cached(request, public_read_cache.LIVE_RANKINGS, key, render)


@router.get(
    "/live/players/{player_id}",
    response_model=LivePlayerRankResp,
    summary="Get one player's live ranking and its history",
    description=(
        "One player's place on this morning's two boards with his moves over a day and a week, how long "
        "ESPN has held its own rank for him, and his rank on every stored day of the season, oldest first. "
        "`points` and `categories` are null when he is not on the newest board; his history still lists "
        "the days he was. A player with no stored rank this season returns a successful response with an "
        "empty history."
    ),
    responses={
        304: {"description": "Not modified — the client's `If-None-Match` matches the current response"},
        404: {"description": "Player not found"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_live_player_ranking(
    request: Request,
    player_id: int = Path(..., gt=0, description="NBA player ID"),
):
    return await serve_cached_envelope(
        request,
        public_read_cache.LIVE_RANKING_PLAYER,
        public_read_cache.key(player_id),
        lambda: LiveRankingsService.get_player(player_id),
    )


RESPONSE_CACHE = ResponseCache(
    "rankings",
    ttl_seconds=settings.rankings_cache_ttl_seconds,
    max_entries=settings.rankings_cache_max_entries,
)


def parse_categories(csv: Optional[str]) -> Optional[list[str]]:
    """Split a comma-separated list of category keys; unknown keys are a 422."""
    if csv is None:
        return None
    keys: list[str] = []
    for raw in csv.split(","):
        key = raw.strip().lower()
        if key and key not in keys:
            keys.append(key)
    unknown = [k for k in keys if k not in RANKABLE_KEYS]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown category key(s): {', '.join(unknown)}. Allowed: {', '.join(RANKABLE_KEYS)}",
        )
    return keys or None


@router.get(
    "/",
    response_model=RankingsResp,
    summary="Get player rankings",
    description=(
        "Returns all NBA players ranked by fantasy points (`format=points`, the default) "
        "or by summed per-category z-scores for head-to-head category leagues "
        "(`format=categories`). "
        "Use `window=7`, `window=14`, or `window=30` for rolling averages "
        "over the last N calendar days. Omit for full-season rankings.\n\n"
        "Responses are cached briefly and carry an `ETag`; a conditional request "
        "with `If-None-Match` is answered 304."
    ),
    responses={
        200: {"description": "Rankings retrieved successfully (an empty list with a message before opening night)"},
        304: {"description": "Not modified — the client's `If-None-Match` matches the current response"},
        400: {"description": "Rejected by the rankings service"},
        422: {"description": "Invalid window, format, or category key"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_rankings(
    request: Request,
    window: Optional[RollingWindow] = Query(
        None,
        description="Rolling day window for averages: 7, 14, or 30. Omit for full-season.",
    ),
    format: Literal["points", "categories"] = Query(
        "points",
        description="Ranking format: `points` (fantasy points) or `categories` (sum of category z-scores).",
    ),
    categories: Optional[str] = Query(
        None,
        description=(
            "Comma-separated category keys for `format=categories`; defaults to standard 9-cat. "
            f"Allowed: {', '.join(RANKABLE_KEYS)}."
        ),
    ),
    min_games: Optional[int] = Query(
        None,
        ge=1,
        le=82,
        description=(
            "Minimum games played to be ranked (`format=categories` only). "
            "Defaults to 1 for every window — the floor is an opt-in filter."
        ),
    ),
):
    keys = parse_categories(categories)

    if not RESPONSE_CACHE.enabled:
        return respond(await RankingsService.get_rankings(
            window=window, format=format, categories=keys, min_games=min_games,
        ))

    # `categories` and `min_games` only shape a category response; folding them
    # away for points keeps 82 min_games values from becoming 82 identical entries.
    cache_key = (
        (window, format, tuple(keys) if keys else None, min_games)
        if format == "categories" else (window, format, None, None)
    )

    async def render() -> bytes:
        return await render_envelope("rankings.serialize", await RankingsService.get_rankings(
            window=window, format=format, categories=keys, min_games=min_games,
        ))

    return await serve_cached(request, RESPONSE_CACHE, cache_key, render)
