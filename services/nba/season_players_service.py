"""
Every player's season so far in one read: who he is, his team, his averages a game and whether he is hurt.

    GET /players/season  ->  SeasonPlayersService.everyone

What a table of players or a team's own list is drawn from, without a request per team. The averages are his latest row in
`nba.player_season_stats`, the same one a team's roster shows (nba_team_roster_service.py).
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from db.base import db_operation
from schemas.common import ApiStatus
from schemas.player_lines import SeasonPlayer, SeasonPlayersData, SeasonPlayersResp
from services.nba.return_days import expected_back

_A_GAME = ("fpts", "min", "pts", "reb", "ast", "stl", "blk", "tov", "fg3m")


def _rate(makes: int, attempts: int) -> Optional[float]:
    return round(makes / attempts * 100, 1) if attempts else None


def _player(row: PlayerSeasonStats, hurt: Optional[PlayerInjury], back: Optional[date]) -> SeasonPlayer:
    return SeasonPlayer(
        nba_player_id=row.player_id,
        name=row.player.name,
        team=row.team_id,
        position=row.player.position,
        gp=row.gp,
        **{stat: round(getattr(row, stat) / row.gp, 1) for stat in _A_GAME},
        fg_pct=_rate(row.fgm, row.fga),
        ft_pct=_rate(row.ftm, row.fta),
        injury_status=hurt.status if hurt else None,
        expected_return=back,
    )


class SeasonPlayersService:

    @staticmethod
    @db_operation("players.season")
    def everyone() -> SeasonPlayersResp:
        season = PlayerSeasonStats.available_season()
        rows = [row for row in PlayerSeasonStats.latest_per_player(season) if row.gp]
        injuries = {injury.player_id: injury for injury in PlayerInjury.get_injured_players()}
        back = expected_back(injuries.values())
        players = [_player(row, injuries.get(row.player_id), back.get(row.player_id)) for row in rows]
        players.sort(key=lambda p: (-(p.fpts or 0), p.nba_player_id))
        return SeasonPlayersResp(
            status=ApiStatus.SUCCESS,
            message=f"{len(players)} player(s)",
            data=SeasonPlayersData(season=season, as_of_date=max((row.as_of_date for row in rows), default=None), players=players),
        )
