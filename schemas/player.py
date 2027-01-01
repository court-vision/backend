from datetime import date
from typing import List, Optional

from pydantic import Field

from .common import ApiModel, BaseResponse
# One game-log model, shared. Two of them, named alike, made the OpenAPI export
# non-deterministic (see migration-free fix in #24); one of them makes the
# question moot, and both endpoints now describe a game the same way.
from .player_games import GameLog


class AvgStats(ApiModel):
    avg_fpts: float
    avg_points: float
    avg_rebounds: float
    avg_assists: float
    avg_steals: float
    avg_blocks: float
    avg_turnovers: float
    avg_minutes: float
    avg_fg_pct: float
    avg_fg3_pct: float
    avg_ft_pct: float
    # Shooting efficiency
    avg_ts_pct: float
    avg_efg_pct: float
    avg_three_rate: float
    avg_ft_rate: float
    # Volume averages
    avg_fgm: float
    avg_fga: float
    avg_fg3m: float
    avg_fg3a: float
    avg_ftm: float
    avg_fta: float


class AdvancedStatsData(ApiModel):
    """Advanced stats from pipeline - always season-level."""
    off_rating: Optional[float] = None
    def_rating: Optional[float] = None
    net_rating: Optional[float] = None
    usg_pct: Optional[float] = None
    ast_pct: Optional[float] = None
    ast_to_tov: Optional[float] = None
    reb_pct: Optional[float] = None
    oreb_pct: Optional[float] = None
    dreb_pct: Optional[float] = None
    tov_pct: Optional[float] = None
    pace: Optional[float] = None
    pie: Optional[float] = None
    plus_minus: Optional[float] = None


class PlayerStats(ApiModel):
    id: int
    name: str
    team: str
    games_played: int
    window: str
    window_games: int
    avg_stats: AvgStats
    advanced_stats: Optional[AdvancedStatsData] = None
    game_logs: List[GameLog]
    # What one of each stat is worth in a game log's `fpts`, by the log's own field names
    point_weights: dict[str, float]


class PlayerStatsResp(BaseResponse):
    data: PlayerStats | None = None


class PercentileData(ApiModel):
    avg_fpts: int
    avg_points: int
    avg_rebounds: int
    avg_assists: int
    avg_steals: int
    avg_blocks: int
    avg_turnovers: int
    avg_minutes: int
    avg_fg_pct: int
    avg_fg3_pct: int
    avg_ft_pct: int
    # Threes made: the 9-cat category (3P% is not one). Feeds the player card.
    avg_fg3m: int


class PlayerPercentilesResp(BaseResponse):
    data: PercentileData | None = None


class PlayerStatusData(ApiModel):
    status: Optional[str]          # "Out"/"Doubtful"/"Questionable"/"Probable"/"Available"
    injury_type: Optional[str]
    injury_detail: Optional[str]
    expected_return: Optional[str]
    report_date: Optional[str]
    # Days between report_date and today's NBA date. Never more than
    # CURRENT_REPORT_MAX_AGE_DAYS: an older report is not returned at all.
    report_age_days: int


class PlayerStatusResp(BaseResponse):
    data: Optional[PlayerStatusData] = None


class OwnershipDay(ApiModel):
    """The share of ESPN leagues that rostered a player on one stored day."""

    day: date
    pct: float = Field(description="Percent of ESPN leagues that roster him, 0 to 100, to one decimal")


class PlayerOwnershipData(ApiModel):
    current_ownership: float       # 0–100
    prev_ownership: Optional[float]
    change: Optional[float]        # percentage point delta
    snapshot_date: str
    history: list[OwnershipDay] = Field(
        default_factory=list,
        description=(
            "His reading on every stored day since this season's opening night, oldest first, whatever `days` is. "
            "A day without a reading is left out. Empty before opening night."
        ),
    )


class PlayerOwnershipResp(BaseResponse):
    data: Optional[PlayerOwnershipData] = None
