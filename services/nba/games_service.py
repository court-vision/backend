"""
Service for game-related operations.

Today's slate carries each game's live score, status, period and clock. They
come from the live pipeline's newest score snapshot of the game
(nba.live_game_score_snapshots), which is the game as its live box score had it
within the last few seconds. The NBA itself is never asked: the data platform
is the only service that reads it, so with its live pipeline down the slate
stands where it was last read. A snapshot is not taken over a stored row that
is further along: a final the game log has written since stands.

Today's slate also says how old the newest of those snapshots is (`live_age_ms`,
core/live_age.py), so a screen can time its next read to the next write.
"""

from collections.abc import Mapping
from datetime import date


from cv_core.schedule_service import get_upcoming_games_on_date
from core.live_age import live_age_ms
from cv_core.logging import get_logger
from cv_core.db.models.nba.games import Game, STATUS_ORDER
from cv_core.db.models.nba.live_game_score_snapshots import LatestSnapshot, LiveGameScoreSnapshot
from db.base import DB_RUNTIME_ERRORS, run_db
from schemas.common import ApiStatus
from schemas.games import GamesOnDateResp, GamesOnDateData, GameInfo
from schemas.teams import GameScoreSnapshot


# The shared 6 AM ET rule; the alias keeps this module's historical name.
from cv_core.nba_calendar import nba_date_et as _get_nba_today  # noqa: E402


_GAME_STATUS_MAP = {1: "scheduled", 2: "in_progress", 3: "final"}


def live_fields(game: Mapping, snapshot: LatestSnapshot | GameScoreSnapshot | None) -> dict:
    """A stored game's live score, status, period and clock, from its newest snapshot; nothing without one.

    Nothing either when the stored row is further along than the snapshot. The
    game log closes a game with its final score whether or not the live
    pipeline saw the end of it, and a snapshot left mid-game by a pipeline that
    stopped would otherwise reopen it.
    """
    if snapshot is None:
        return {}
    status = _GAME_STATUS_MAP.get(snapshot.game_status, game["status"])
    if STATUS_ORDER.get(status, 0) < STATUS_ORDER.get(game["status"], 0):
        return {}
    return {
        "home_score": snapshot.home_score, "away_score": snapshot.away_score,
        "status": status, "period": snapshot.period,
        "game_clock": snapshot.game_clock if status == "in_progress" else None,
    }


class GamesService:
    """Service for retrieving game information."""

    @staticmethod
    def _stored_games(game_date: date) -> list[dict]:
        return [
            {
                "game_id": g.game_id,
                "game_date": g.game_date.isoformat(),
                "home_team": g.home_team_id,
                "away_team": g.away_team_id,
                "home_score": g.home_score,
                "away_score": g.away_score,
                "status": g.status,
                "arena": g.arena,
                "period": None,
                "game_clock": None,
                "start_time_et": g.start_time_et.strftime("%H:%M") if g.start_time_et else None,
            }
            for g in Game.get_games_on_date(game_date)
        ]

    @staticmethod
    def _stored_today(game_date: date) -> tuple[list[dict], dict[str, LatestSnapshot]]:
        """Today's stored games and the live pipeline's newest snapshot of each, on one connection."""
        stored = GamesService._stored_games(game_date)
        try:
            snapshots = LiveGameScoreSnapshot.latest_by_game(game["game_id"] for game in stored)
        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            # The stored games still answer, without their live scores.
            get_logger().warning("live_snapshot_overlay_failed", error=str(e), date=game_date.isoformat())
            snapshots = {}
        return stored, snapshots

    @staticmethod
    async def get_games_on_date(game_date: date) -> GamesOnDateResp:
        """
        Get all games on a specific date.

        For today's NBA date, each game's live score, status, period and clock
        are overlaid on top of the DB records (which are written once at
        scheduling time and once when the game is complete), so callers get
        the freshest available state without a separate endpoint. See the
        module docstring for where they come from.

        Args:
            game_date: Date to query

        Returns:
            GamesOnDateResp with list of games
        """
        log = get_logger()

        try:
            today = game_date == _get_nba_today()
            snapshots: dict[str, LatestSnapshot] = {}
            if today:
                stored, snapshots = await run_db("games.on_date", GamesService._stored_today, game_date)
            else:
                stored = await run_db("games.on_date", GamesService._stored_games, game_date)

            if stored:
                game_list = [GameInfo(**{**g, **live_fields(g, snapshots.get(g["game_id"]))}) for g in stored]
            else:
                games = get_upcoming_games_on_date(game_date)
                game_list = [
                    GameInfo(
                        game_id=None,
                        game_date=game_date.isoformat(),
                        home_team=game["homeTeam"],
                        away_team=game["awayTeam"],
                        home_score=None,
                        away_score=None,
                        status="scheduled",
                        arena=None,
                        period=None,
                        game_clock=None,
                    )
                    for game in games
                    if game.get("homeTeam") and game.get("awayTeam")
                ]

            return GamesOnDateResp(
                status=ApiStatus.SUCCESS,
                message=f"Found {len(game_list)} games on {game_date.isoformat()}",
                data=GamesOnDateData(
                    date=game_date.isoformat(),
                    games=game_list,
                    count=len(game_list),
                    live_age_ms=live_age_ms(snapshot.captured_at for snapshot in snapshots.values()),
                ),
            )

        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            log.error("games_fetch_error", error=str(e), date=game_date.isoformat())
            return GamesOnDateResp(
                status=ApiStatus.ERROR,
                message="Failed to fetch games",
                data=None,
            )
