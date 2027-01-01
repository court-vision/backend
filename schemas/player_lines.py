"""
Players' averages over their last games (GET /teams/{id}/player-lines and the demo's
GET /week/sample/player-lines; services/nba/player_lines_service.py), and everybody's over the season
(GET /players/season; services/nba/season_players_service.py).
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from schemas.common import ApiModel, BaseResponse

# A stat window as every player read names it: the whole season, or his last N games.
WINDOW_PATTERN = "^(season|l[1-9][0-9]?)$"


class PlayerLine(ApiModel):
    """One player's averages a game over the window."""
    nba_player_id: int
    gp: int                                      # games it covers: fewer than N when he hasn't played N
    fpts: Optional[float] = None                 # under the league's own scoring; None in a category league
    min: float
    pts: float
    reb: float
    ast: float
    stl: float
    blk: float
    tov: float
    fg3m: float
    fg_pct: Optional[float] = None               # makes over attempts, 0-100; None without an attempt
    ft_pct: Optional[float] = None


class PlayerLinesData(ApiModel):
    window: str                                  # season, or lN
    season: str                                  # the season the games are from: last season's until this one's first
    lines: list[PlayerLine] = []                 # a player with no game that season has none


class PlayerLinesResp(BaseResponse):
    data: Optional[PlayerLinesData] = None


class SeasonPlayer(PlayerLine):
    """A player and his averages a game this season, fantasy points under the standard scoring."""
    name: str
    team: Optional[str] = None                   # the team his last game was for
    position: Optional[str] = None               # "F-C"
    injury_status: Optional[str] = None
    expected_return: Optional[date] = None       # the day he is expected back, while he is hurt (services/nba/return_days.py)


class SeasonPlayersData(ApiModel):
    season: str                                  # last season's until this one's first game
    as_of_date: Optional[date] = None            # the newest day the averages go through; None without any
    players: list[SeasonPlayer] = []             # most fantasy points a game first


class SeasonPlayersResp(BaseResponse):
    """Response for GET /v1/players/season."""
    data: Optional[SeasonPlayersData] = None
