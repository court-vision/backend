"""
Service for player trend operations.
"""

from cv_core.logging import get_logger
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.player_rolling_stats import PlayerRollingStats
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from services.nba.players_list_service import PlayersListService
from cv_core.db.models.nba.player_ownership import PlayerOwnership
from db.base import DB_RUNTIME_ERRORS, db_operation
from schemas.common import ApiStatus
from schemas.player_trends import (
    PlayerTrendsResp,
    PlayerTrendsData,
    TrendPeriod,
    OwnershipTrend,
)


class TrendsService:
    """Service for retrieving player trends."""

    @staticmethod
    @db_operation("players.trends")
    def get_player_trends(player_id: int) -> PlayerTrendsResp:
        """
        Get trend data for a player.

        Args:
            player_id: NBA player ID

        Returns:
            PlayerTrendsResp with trend data
        """
        log = get_logger()

        try:
            # Get player info
            player = Player.get_or_none(Player.id == player_id)
            if not player:
                return PlayerTrendsResp(
                    status=ApiStatus.NOT_FOUND,
                    message=f"Player with ID {player_id} not found",
                    data=None,
                )

            trends = {}

            # Fetch pre-materialized rolling averages for each window
            for period_name, window in [
                ("last_7_days", 7),
                ("last_14_days", 14),
                ("last_30_days", 30),
            ]:
                latest_date = PlayerRollingStats.latest_fresh_date(window)
                if latest_date is None:
                    continue
                record = (
                    PlayerRollingStats.select()
                    .where(
                        (PlayerRollingStats.player == player_id)
                        & (PlayerRollingStats.window_days == window)
                        & (PlayerRollingStats.as_of_date == latest_date)
                    )
                    .order_by(PlayerRollingStats.as_of_date.desc())
                    .first()
                )
                if record and record.gp > 0:
                    trends[period_name] = TrendPeriod(
                        avg_fpts=round(float(record.fpts), 1),
                        games=record.gp,
                        as_of_date=record.as_of_date.isoformat(),
                    )

            # Current league-wide rank, from nba.rankings. The `rank` column on
            # player_season_stats used to fill this, but it ranked only the
            # players who had a row written that night -- a cohort artifact, not
            # a standing.
            current_rank = PlayersListService._league_ranks([player_id]).get(player_id)

            latest_season_stats = (
                PlayerSeasonStats.select()
                .where(PlayerSeasonStats.player_id == player_id)
                .order_by(PlayerSeasonStats.as_of_date.desc())
                .first()
            )
            current_team = latest_season_stats.team_id if latest_season_stats else None

            # Get ownership trend
            ownership_trend = None
            ownership_records = PlayerOwnership.get_player_trend(player_id, days=7)
            if ownership_records:
                current = float(ownership_records[-1].rost_pct)
                past = float(ownership_records[0].rost_pct) if len(ownership_records) > 1 else current
                ownership_trend = OwnershipTrend(
                    current=round(current, 1),
                    change_7d=round(current - past, 1),
                )

            return PlayerTrendsResp(
                status=ApiStatus.SUCCESS,
                message=f"Trends for {player.name}",
                data=PlayerTrendsData(
                    player_id=player_id,
                    player_name=player.name,
                    team=current_team,
                    current_rank=current_rank,
                    trends=trends,
                    ownership=ownership_trend,
                ),
            )

        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            log.error("player_trends_error", error=str(e), player_id=player_id)
            return PlayerTrendsResp(
                status=ApiStatus.ERROR,
                message="Failed to fetch player trends",
                data=None,
            )
