"""
Schemas for team-related API responses.
"""

from datetime import date
from typing import Optional
from pydantic import Field
from schemas.common import ApiModel, BaseResponse


class ScheduleGame(ApiModel):
    """Individual game in a team's schedule."""

    date: str = Field(..., description="Game date (YYYY-MM-DD)")
    opponent: str = Field(..., description="Opponent team abbreviation")
    home: bool = Field(..., description="Whether this is a home game")
    back_to_back: bool = Field(..., description="Whether this game is a back-to-back")
    status: str = Field(..., description="Game status: scheduled, in_progress, or final")
    team_score: Optional[int] = Field(default=None, description="Team's score (if game completed)")
    opponent_score: Optional[int] = Field(default=None, description="Opponent's score (if game completed)")
    opponent_def_rating: Optional[float] = Field(default=None, description="Opponent's defensive rating (points allowed per 100 possessions)")
    cup_final: bool = Field(default=False, description="The NBA Cup final, which is in no team's record")


class TeamScheduleData(ApiModel):
    """Response data for a team's schedule."""

    team: str = Field(..., description="Team abbreviation")
    team_name: str = Field(..., description="Full team name")
    schedule: list[ScheduleGame] = Field(default_factory=list, description="List of games")
    remaining_games: int = Field(..., description="Number of remaining scheduled games")
    total_games: int = Field(..., description="Total games in response")


class TeamScheduleResp(BaseResponse):
    """Response for GET /v1/teams/{abbrev}/schedule."""

    data: Optional[TeamScheduleData] = None


# ── NBA Team Stats ────────────────────────────────────────────────────────────

class NBATeamStatsData(ApiModel):
    """Season-to-date stats for an NBA team."""

    team: str
    team_name: str
    conference: str
    division: str
    as_of_date: str
    season: str
    gp: Optional[int] = None
    w: Optional[int] = None
    l: Optional[int] = None
    w_pct: Optional[float] = None
    pts: Optional[float] = None
    reb: Optional[float] = None
    ast: Optional[float] = None
    stl: Optional[float] = None
    blk: Optional[float] = None
    tov: Optional[float] = None
    fg_pct: Optional[float] = None
    fg3_pct: Optional[float] = None
    ft_pct: Optional[float] = None
    off_rating: Optional[float] = None
    def_rating: Optional[float] = None
    net_rating: Optional[float] = None
    pace: Optional[float] = None
    ts_pct: Optional[float] = None
    efg_pct: Optional[float] = None
    pie: Optional[float] = None


class NBATeamStatsResp(BaseResponse):
    """Response for GET /v1/teams/{abbrev}/stats."""

    data: Optional[NBATeamStatsData] = None


class NBATeamsData(ApiModel):
    """Every NBA team's season-to-date stats."""

    season: Optional[str] = Field(default=None, description="Season the stats are from; null when none are stored")
    teams: list[NBATeamStatsData] = Field(
        default_factory=list, description="One entry per team with games in that season, by abbreviation")


class NBATeamsResp(BaseResponse):
    """Response for GET /v1/teams."""

    data: Optional[NBATeamsData] = None


# ── NBA Team Roster ───────────────────────────────────────────────────────────

class NBATeamRosterPlayer(ApiModel):
    """Player on an NBA team roster with per-game averages."""

    player_id: int
    name: str
    position: Optional[str] = None
    gp: int
    pts: float
    reb: float
    ast: float
    stl: float
    blk: float
    tov: float
    fpts: float
    fg_pct: Optional[float] = None
    fg3_pct: Optional[float] = None
    ft_pct: Optional[float] = None
    injury_status: Optional[str] = None
    expected_return: Optional[date] = Field(
        default=None, description="The day he is expected back, while he is hurt: a note's when there is one, and ESPN's "
                                  "otherwise. Null when nobody gives one")


class NBATeamRosterData(ApiModel):
    """Roster data for an NBA team."""

    team: str
    team_name: str
    players: list[NBATeamRosterPlayer]
    as_of_date: str
    season: Optional[str] = Field(default=None, description="Season supplying the roster's last known team assignments and statistics")


class NBATeamRosterResp(BaseResponse):
    """Response for GET /v1/teams/{abbrev}/roster."""

    data: Optional[NBATeamRosterData] = None


# ── NBA Team Live Game ────────────────────────────────────────────────────────

class GameScoreSnapshot(ApiModel):
    """Score snapshot for an NBA game at a specific point in time."""

    captured_at: str          # ISO 8601 datetime (UTC)
    period: Optional[int] = None
    game_clock: Optional[str] = None
    home_score: int
    away_score: int
    game_status: int          # 1=scheduled, 2=in_progress, 3=final
    home_win_chance: Optional[float] = Field(
        default=None,
        description="The home side's chance to win at this snapshot, 0 to 1 (the features service's "
        "model); null where it couldn't be worked out",
    )


class TopPerformer(ApiModel):
    """Top performer in a game."""

    player_id: int
    name: str
    pts: int
    reb: int
    ast: int
    stl: int
    blk: int
    min: int
    fgm: int
    fga: int
    fg3m: int


class InjuredPlayer(ApiModel):
    """Player with an injury status."""

    player_id: int
    name: str
    status: str
    injury_type: Optional[str] = None
    expected_return: Optional[str] = None


class NBATeamLiveGameData(ApiModel):
    """Current, most recent, or upcoming game for an NBA team."""

    game_id: Optional[str] = None
    game_date: str
    home_team: str
    away_team: str
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    status: str  # "scheduled" | "in_progress" | "final"
    period: Optional[int] = None
    game_clock: Optional[str] = None
    start_time_et: Optional[str] = None
    arena: Optional[str] = None
    home_periods: list[int] = Field(default_factory=list)
    away_periods: list[int] = Field(default_factory=list)
    home_top_performers: list[TopPerformer] = Field(default_factory=list)
    away_top_performers: list[TopPerformer] = Field(default_factory=list)
    injured_players: list[InjuredPlayer] = Field(default_factory=list)
    is_today: bool = False
    is_upcoming: bool = False
    score_history: list[GameScoreSnapshot] = Field(default_factory=list)


class NBATeamLiveGameResp(BaseResponse):
    """Response for GET /v1/teams/{abbrev}/live-game."""

    data: Optional[NBATeamLiveGameData] = None
