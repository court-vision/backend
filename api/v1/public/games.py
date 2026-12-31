"""
Public API routes for game information.
"""

from datetime import date, timedelta

from fastapi import APIRouter, Request, Path
from schemas.common import ApiStatus
from schemas.games import GameDetailResp, GamePlaysResp, GamesOnDateResp
from services.nba.game_detail_service import GameDetailService
from services.nba.game_plays_service import GamePlaysService
from services.nba import game_chance
from services.nba.games_service import GamesService
from core import public_read_cache as caches
from core.http_cache import Uncacheable, serve_cached, serialize_model, serve_cached_envelope
from cv_core.nba_calendar import nba_date_et
from core.responses import respond
from core.rate_limit import limiter, PUBLIC_RATE_LIMIT

router = APIRouter(prefix="/games", tags=["Games"])


@router.get(
    "/{game_date}",
    response_model=GamesOnDateResp,
    summary="Get games on a date",
    description="Returns all NBA games scheduled for or played on a specific date.",
    responses={
        200: {"description": "Games retrieved successfully"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_games_on_date(
    request: Request,
    game_date: date = Path(..., description="Date in YYYY-MM-DD format"),
) -> GamesOnDateResp:
    """Get all games on a specific date."""
    today = nba_date_et()
    if game_date == today:
        # Today's slate carries each game's live score and clock (the live
        # pipeline's newest snapshot): never cached, and no cache headers,
        # exactly as before.
        return respond(await GamesService.get_games_on_date(game_date))
    # Two or more nights back the games are final. Last night's stay on the
    # short TTL: the post-game run that writes their final scores can still be
    # retrying after the 6 AM ET date flip (gofer asks until mid-morning).
    settled = game_date < today - timedelta(days=1)
    return await serve_cached_envelope(
        request, caches.GAMES_SETTLED if settled else caches.GAMES, caches.key(game_date),
        lambda: GamesService.get_games_on_date(game_date),
    )


@router.get(
    "/{game_date}/{game_id}",
    response_model=GameDetailResp,
    summary="Get one game",
    description=(
        "One game of a night: its score, the score by period, the score through the game, and every "
        "player's line. A finished game comes back as it stood at the final buzzer: the lines are the "
        "settled game log once the post-game run has written it, the live box score's last read before."
    ),
    responses={
        200: {"description": "Game retrieved successfully"},
        404: {"description": "No such game on this date"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_game(
    request: Request,
    game_date: date = Path(..., description="Date in YYYY-MM-DD format"),
    game_id: str = Path(..., pattern=r"^\d{10}$", description="NBA game ID (e.g. 0022600001)"),
) -> GameDetailResp:
    """Get one game, frozen at the final buzzer once it is over."""
    today = nba_date_et()
    produce = lambda: GameDetailService.get_game(game_date, game_id)  # noqa: E731
    cache = caches.GAME_DETAIL_SETTLED if game_date < today - timedelta(days=1) else caches.GAME_DETAIL
    if not cache.enabled:
        return respond(await produce())

    async def render() -> bytes:
        resp = await produce()
        # Kept only once the game is over and whole: tonight's games move, and
        # a final whose plays aren't all in, and so has no period line, or whose
        # win chance the features service did not answer, is asked again.
        game = resp.data.game if resp.status == ApiStatus.SUCCESS and resp.data else None
        if (game is None or game.status != "final" or not (resp.data.home_periods and resp.data.away_periods)
                or game_chance.missing(resp.data.score_history, game_id)):
            raise Uncacheable(resp)
        return serialize_model(resp)

    return await serve_cached(request, cache, caches.key(game_date, game_id), render)


@router.get(
    "/{game_date}/{game_id}/plays",
    response_model=GamePlaysResp,
    summary="Get a game's plays",
    description=(
        "Every play of one game, in order: shots, free throws, rebounds, turnovers, fouls and the rest, each "
        "with the score after it. A game in play has them up to a few seconds ago. The league corrects plays "
        "as it goes, so one can change, move or disappear between two reads."
    ),
    responses={
        200: {"description": "Plays retrieved successfully"},
        404: {"description": "No such game on this date"},
        429: {"description": "Rate limit exceeded"},
    },
)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_game_plays(
    request: Request,
    game_date: date = Path(..., description="Date in YYYY-MM-DD format"),
    game_id: str = Path(..., pattern=r"^\d{10}$", description="NBA game ID (e.g. 0022600001)"),
) -> GamePlaysResp:
    """Get every play of one game, in order."""
    produce = lambda: GamePlaysService.get_plays(game_date, game_id)  # noqa: E731
    # Last night's can still be corrected (the post-game run reads each game once more)
    if game_date >= nba_date_et() - timedelta(days=1) or not caches.GAME_PLAYS_SETTLED.enabled:
        return respond(await produce())

    async def render() -> bytes:
        resp = await produce()
        # A past game with no plays yet, or cut short, is filled in by a later post-game run
        if resp.status != ApiStatus.SUCCESS or resp.data is None or not resp.data.final:
            raise Uncacheable(resp)
        return serialize_model(resp)

    return await serve_cached(request, caches.GAME_PLAYS_SETTLED, caches.key(game_date, game_id), render)
