from datetime import date
from typing import Optional

from pydantic import BaseModel

from schemas.common import ApiModel, BaseResponse


class BreakoutBeneficiary(ApiModel):
    """The player expected to benefit from the minutes vacuum."""
    player_id: int
    nba_player_id: Optional[int] = None  # NBA (nba_api) player ID for terminal navigation
    name: str
    team: str
    position: str
    depth_rank: int          # His place by season minutes among his team's players expected to play
    avg_min: float
    avg_fpts: float
    games_remaining: int
    has_b2b: bool


class BreakoutInjuredPlayer(ApiModel):
    """The prominent injured player creating the opportunity."""
    player_id: int
    name: str
    avg_min: float
    status: str  # "Out" or "Doubtful"
    expected_return: Optional[date] = None


class BreakoutSignals(ApiModel):
    """Evidence supporting this breakout recommendation."""
    depth_rank: int
    projected_min_boost: float   # projected minutes in his next game above his season's
    # His games without the absent player: null until the pricing engine returns them
    opp_min_avg: Optional[float] = None
    opp_fpts_avg: Optional[float] = None
    opp_game_count: int = 0
    breakout_score: float        # what the list is ordered by: the minutes boost


class BreakoutCandidateResp(ApiModel):
    """A single breakout streamer recommendation."""
    beneficiary: BreakoutBeneficiary
    injured_player: BreakoutInjuredPlayer
    signals: BreakoutSignals


class BreakoutData(ApiModel):
    as_of_date: date
    candidates: list[BreakoutCandidateResp]


class BreakoutResp(BaseResponse):
    data: Optional[BreakoutData] = None
