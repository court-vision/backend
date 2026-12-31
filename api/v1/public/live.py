"""
Live Game Data - Public Read Endpoints

Read-only endpoints for current in-game stats and scoreboard data.
No authentication required.
"""

from fastapi import APIRouter, Request

from core.live_age import live_age_ms
from cv_core.logging import get_logger
from core.rate_limit import limiter, PUBLIC_RATE_LIMIT
from core.responses import respond
from cv_core.db.models.nba.live_player_stats import LivePlayerStats
from cv_core.db.models.nba.players import Player
from db.base import db_operation
from services.nba.games_service import _GAME_STATUS_MAP, GamesService
from schemas.live import LivePlayersResp, ScoreboardResp

router = APIRouter(prefix="/live", tags=["Live"])
log = get_logger("live_api")


from cv_core.nba_calendar import nba_date_et as _get_nba_date  # noqa: E402


@router.get("/players/today", response_model=LivePlayersResp)
@limiter.limit(PUBLIC_RATE_LIMIT)
@db_operation("live.players_today")
def get_live_players_today(request: Request) -> dict:
    """
    Get live stats for all players with games today.

    Returns current box score stats for every player in an active or
    recently-completed game, ordered by fantasy points descending.
    Written every 15 seconds by the live pipeline while games are on;
    `live_age_ms` says how old its newest write is (core/live_age.py).
    """
    game_date = _get_nba_date()
    log.debug("live_players_request", game_date=str(game_date))

    rows = list(
        LivePlayerStats
        .select(LivePlayerStats, Player)
        .join(Player)
        .where(LivePlayerStats.game_date == game_date)
        .order_by(LivePlayerStats.fpts.desc())
    )

    players = [
        {
            "espn_id": row.player.espn_id,
            "player_id": row.player_id,
            "player_name": row.player.name,
            "game_id": row.game_id,
            "game_date": str(row.game_date),
            "game_status": row.game_status,
            "period": row.period,
            "game_clock": row.game_clock,
            "fpts": row.fpts,
            "pts": row.pts,
            "reb": row.reb,
            "ast": row.ast,
            "stl": row.stl,
            "blk": row.blk,
            "tov": row.tov,
            "min": row.min,
            "fgm": row.fgm,
            "fga": row.fga,
            "fg3m": row.fg3m,
            "fg3a": row.fg3a,
            "ftm": row.ftm,
            "fta": row.fta,
            "last_updated": row.last_updated.isoformat() if row.last_updated else None,
        }
        for row in rows
    ]

    return {
        "status": "success",
        "message": f"Live stats for {game_date}",
        "data": {
            "game_date": str(game_date),
            "player_count": len(players),
            "players": players,
            "live_age_ms": live_age_ms(row.last_updated for row in rows),
        },
    }


@router.get("/scoreboard", response_model=ScoreboardResp, deprecated=True)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_live_scoreboard(request: Request) -> dict:
    """
    Going away: `GET /v1/games/{date}` says all of this and more, and no client of ours asks here.

    Each of today's games with its status, period and game clock.
    """
    game_date = _get_nba_date()
    slate = await GamesService.get_games_on_date(game_date)
    if slate.data is None:
        return respond(slate)
    statuses = {word: number for number, word in _GAME_STATUS_MAP.items()}
    games = [game for game in slate.data.games if game.game_id]

    return {
        "status": "success",
        "message": f"Scoreboard for {game_date}",
        "data": {
            "game_date": str(game_date),
            "game_count": len(games),
            "games": [
                {
                    "game_id": game.game_id,
                    "game_status": statuses.get(game.status, 1),
                    "game_status_label": game.status,
                    "period": game.period,
                    "game_clock": game.game_clock,
                }
                for game in games
            ],
        },
    }
