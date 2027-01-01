"""
Service for NBA team season stats.
"""

from cv_core.logging import get_logger
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.nba.team_stats import TeamStats
from db.base import DB_RUNTIME_ERRORS, db_operation
from schemas.common import ApiStatus
from schemas.teams import NBATeamsData, NBATeamsResp, NBATeamStatsResp, NBATeamStatsData

# The columns NUMERIC gives back as Decimal, which a response carries as a float.
_RATES = (
    "w_pct", "pts", "reb", "ast", "stl", "blk", "tov", "fg_pct", "fg3_pct", "ft_pct",
    "off_rating", "def_rating", "net_rating", "pace", "ts_pct", "efg_pct", "pie",
)


def _sheet(team: NBATeam, stats: TeamStats) -> NBATeamStatsData:
    rates = {name: getattr(stats, name) for name in _RATES}
    return NBATeamStatsData(
        team=team.id,
        team_name=team.name,
        conference=team.conference,
        division=team.division,
        as_of_date=stats.as_of_date.isoformat(),
        season=stats.season,
        gp=stats.gp,
        w=stats.w,
        l=stats.l,
        **{name: float(value) if value is not None else None for name, value in rates.items()},
    )


class NBATeamStatsService:
    """Service for retrieving NBA team season statistics."""

    @staticmethod
    @db_operation("nba_team.stats")
    def get_team_stats(team_abbrev: str) -> NBATeamStatsResp:
        """
        Get the latest season stats for an NBA team.

        Args:
            team_abbrev: Team abbreviation (e.g., 'LAL')

        Returns:
            NBATeamStatsResp with season stats data
        """
        log = get_logger()
        team_id = team_abbrev.upper()

        try:
            team = NBATeam.get_or_none(NBATeam.id == team_id)
            if not team:
                return NBATeamStatsResp(
                    status=ApiStatus.NOT_FOUND,
                    message=f"Team '{team_id}' not found",
                    data=None,
                )

            stats = TeamStats.get_latest_for_team(team_id)
            if not stats:
                return NBATeamStatsResp(
                    status=ApiStatus.NOT_FOUND,
                    message=f"No stats found for team '{team_id}'",
                    data=None,
                )

            return NBATeamStatsResp(
                status=ApiStatus.SUCCESS,
                message=f"Stats for {team.name}",
                data=_sheet(team, stats),
            )

        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            log.error("nba_team_stats_fetch_error", error=str(e), team=team_id)
            return NBATeamStatsResp(
                status=ApiStatus.ERROR,
                message="Failed to fetch team stats",
                data=None,
            )

    @staticmethod
    @db_operation("nba_team.all_stats")
    def get_all_team_stats() -> NBATeamsResp:
        """
        Every team's latest season stats, for what compares teams: records, places, league ranks.

        Only the newest season's rows count. In the season's first days a team that hasn't played yet
        still has last year's as its latest, and that record would stand beside this year's, so it is
        left out until it has one.
        """
        log = get_logger()

        try:
            newest = TeamStats.select(TeamStats.season).order_by(TeamStats.as_of_date.desc()).limit(1).scalar()
            rows = list(
                TeamStats.select(TeamStats, NBATeam)
                .join(NBATeam)
                .where(TeamStats.season == newest)
                .distinct([TeamStats.team])
                .order_by(TeamStats.team, TeamStats.as_of_date.desc())
            ) if newest else []

            return NBATeamsResp(
                status=ApiStatus.SUCCESS,
                message=f"Stats for {len(rows)} teams",
                data=NBATeamsData(season=newest, teams=[_sheet(row.team, row) for row in rows]),
            )

        except DB_RUNTIME_ERRORS:
            raise
        except Exception as e:
            log.error("nba_team_all_stats_fetch_error", error=str(e))
            return NBATeamsResp(
                status=ApiStatus.ERROR,
                message="Failed to fetch team stats",
                data=None,
            )
