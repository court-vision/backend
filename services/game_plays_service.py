"""Every play of one game (GET /v1/games/{date}/{game_id}/plays), as data-platform last stored it.

data-platform reads the league's play-by-play and is the only writer (nba.game_plays); nothing here
goes to the league. A game nobody has read yet (not tipped off, or from before the plays were kept)
is a game with no plays, not an error.
"""

from __future__ import annotations

from datetime import date

from cv_core.logging import get_logger
from db.base import DB_RUNTIME_ERRORS, run_db
from cv_core.db.models.nba.game_plays import GamePlay as StoredPlay
from cv_core.db.models.nba.game_plays import GamePlayFeed
from cv_core.db.models.nba.games import Game
from schemas.common import ApiStatus
from schemas.games import GamePlay, GamePlaysData, GamePlaysResp

_COLUMNS = [getattr(StoredPlay, name) for name in GamePlay.model_fields]


class GamePlaysService:
    @staticmethod
    def _load(game_date: date, game_id: str) -> GamePlaysData | None:
        if not Game.select().where((Game.game_id == game_id) & (Game.game_date == game_date)).exists():
            return None
        # The feed row first, then the plays: a change that lands in between is then in the plays
        # under an older rev, and the reader is handed it again. The other way round it would miss it.
        feed = GamePlayFeed.get_or_none(GamePlayFeed.game_id == game_id)
        if feed is None:
            return GamePlaysData(game_id=game_id, rev=0, final=False)
        plays = StoredPlay.select(*_COLUMNS).where(StoredPlay.game_id == game_id).order_by(StoredPlay.position)
        return GamePlaysData(
            game_id=game_id, rev=feed.rev, final=feed.final, plays=[GamePlay(**row) for row in plays.dicts()]
        )

    @staticmethod
    async def get_plays(game_date: date, game_id: str) -> GamePlaysResp:
        try:
            data = await run_db("games.plays", GamePlaysService._load, game_date, game_id)
        except DB_RUNTIME_ERRORS:
            raise
        except Exception as exc:
            get_logger().error("game_plays_fetch_error", error=str(exc), game_id=game_id)
            return GamePlaysResp(status=ApiStatus.ERROR, message="Failed to fetch the plays", data=None)
        if data is None:
            return GamePlaysResp(
                status=ApiStatus.NOT_FOUND, message=f"No game {game_id} on {game_date.isoformat()}", data=None
            )
        return GamePlaysResp(status=ApiStatus.SUCCESS, message=f"{len(data.plays)} plays", data=data)
