"""
Schemas for player game log API responses.
"""

from typing import Optional
from pydantic import BaseModel, Field
from schemas.common import ApiModel, BaseResponse


class GameLog(ApiModel):
    """Individual game in a player's game log."""

    date: str = Field(..., description="Game date (YYYY-MM-DD)")
    game_id: Optional[str] = Field(None, description="NBA game ID when the stored schedule identifies a unique matchup")
    opponent: Optional[str] = Field(None, description="Opponent team abbreviation")
    home: Optional[bool] = Field(None, description="Whether this was a home game")
    team_score: Optional[int] = Field(None, description="His team's final score; null until the game is final or when the game is unknown")
    opp_score: Optional[int] = Field(None, description="The opponent's final score; null until the game is final or when the game is unknown")
    fpts: int = Field(..., description="Fantasy points scored")
    pts: int = Field(..., description="Points")
    reb: int = Field(..., description="Rebounds")
    ast: int = Field(..., description="Assists")
    stl: int = Field(..., description="Steals")
    blk: int = Field(..., description="Blocks")
    tov: int = Field(..., description="Turnovers")
    min: int = Field(..., description="Minutes played")
    fgm: int = Field(..., description="Field goals made")
    fga: int = Field(..., description="Field goals attempted")
    fg3m: int = Field(..., description="Three-pointers made")
    fg3a: int = Field(..., description="Three-pointers attempted")
    ftm: int = Field(..., description="Free throws made")
    fta: int = Field(..., description="Free throws attempted")


class PlayerGamesData(ApiModel):
    """Response data for a player's game log."""

    player_id: int = Field(..., description="NBA player ID")
    player_name: str = Field(..., description="Player name")
    team: Optional[str] = Field(None, description="Current team abbreviation")
    games: list[GameLog] = Field(default_factory=list, description="List of games")
    total_games: int = Field(..., description="Number of games in response")


class PlayerGamesResp(BaseResponse):
    """Response for GET /v1/players/{id}/games."""

    data: Optional[PlayerGamesData] = None
