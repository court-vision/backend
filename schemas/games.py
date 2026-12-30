"""
Schemas for game-related API responses.
"""

from datetime import datetime
from typing import Literal, Optional
from pydantic import Field
from schemas.common import ApiModel, BaseResponse
from schemas.teams import GameScoreSnapshot


class GameInfo(ApiModel):
    """Individual game information."""

    game_id: Optional[str] = Field(None, description="NBA game ID")
    game_date: str = Field(..., description="Date of the game (YYYY-MM-DD)")
    home_team: str = Field(..., description="Home team abbreviation")
    away_team: str = Field(..., description="Away team abbreviation")
    home_score: Optional[int] = Field(None, description="Home team score (null if not started)")
    away_score: Optional[int] = Field(None, description="Away team score (null if not started)")
    status: str = Field(..., description="Game status: scheduled, in_progress, or final")
    arena: Optional[str] = Field(None, description="Arena name")
    period: Optional[int] = Field(None, description="Current period (null if not started)")
    game_clock: Optional[str] = Field(None, description="Remaining time in period (ISO 8601 duration, null if not live)")
    start_time_et: Optional[str] = Field(None, description="Scheduled tip-off time in ET (HH:MM format)")


class GamesOnDateData(ApiModel):
    """Response data for games on a specific date."""

    date: str = Field(..., description="Date queried (YYYY-MM-DD)")
    games: list[GameInfo] = Field(default_factory=list, description="List of games on this date")
    count: int = Field(..., description="Number of games on this date")
    live_age_ms: Optional[int] = Field(
        None,
        description=(
            "Today only: how old the live pipeline's newest score snapshot of these games was when this "
            "was answered, in milliseconds. Null on any other date and before the first snapshot."
        ),
    )


class GamesOnDateResp(BaseResponse):
    """Response for GET /v1/games/{date}."""

    data: Optional[GamesOnDateData] = None


class GameLine(ApiModel):
    """One player's line in one game."""

    player_id: int = Field(..., description="NBA player ID")
    espn_id: Optional[int] = Field(None, description="ESPN player ID, when mapped")
    player_name: str
    team: Optional[str] = Field(None, description="Abbreviation of the team the player played for; null when it cannot be told")
    min: int = Field(..., description="Whole minutes played (a cameo under a minute is 0)")
    fpts: int
    pts: int
    reb: int
    ast: int
    stl: int
    blk: int
    tov: int
    fgm: int
    fga: int
    fg3m: int
    fg3a: int
    ftm: int
    fta: int
    plus_minus: Optional[int] = Field(None, description="Plus-minus; null on live lines and older settled rows")


class GameDetailData(ApiModel):
    """One game as it stood at its last read: the final buzzer, for a game that is over."""

    game: GameInfo
    home_periods: list[int] = Field(default_factory=list, description="Home points per period (Q1-Q4, then each OT); added up from its plays; empty while they don't add up to its score")
    away_periods: list[int] = Field(default_factory=list, description="Away points per period (Q1-Q4, then each OT)")
    score_history: list[GameScoreSnapshot] = Field(default_factory=list, description="The score through the game, oldest first, from tip to final; empty when no snapshots were kept")
    lines: list[GameLine] = Field(default_factory=list, description="Every player who took the floor, by fantasy points")
    lines_source: Optional[Literal["settled", "live"]] = Field(
        None,
        description="settled: the game log the post-game run wrote; live: the live box score's last read, until the game log lands; null: no lines on record",
    )


class GameDetailResp(BaseResponse):
    """Response for GET /v1/games/{date}/{game_id}."""

    data: Optional[GameDetailData] = None


class GamePlay(ApiModel):
    """One play of a game, in the words Court Vision shows it with."""

    play_id: int = Field(..., description="Names the play within its game; not its place in it")
    position: int = Field(..., description="Its place in the game: plays sorted by this are in order")
    period: int = Field(..., description="1-4, then 5 and up for overtimes")
    clock: str = Field(..., description="Time left in the period (ISO 8601 duration)")
    kind: str = Field(
        ...,
        description=(
            "The league's word for it: 2pt, 3pt, heave, freethrow, rebound, steal, block, turnover, foul, "
            "violation, substitution, timeout, jumpball, period, game; others can appear"
        ),
    )
    team: Optional[str] = Field(None, description="Whose play it is; null for the game's own, such as a period's end")
    player_id: Optional[int] = Field(None, description="NBA id of the player whose play it is; null for a team's play")
    player: Optional[str] = Field(None, description="His name, shortened (V. Wembanyama)")
    words: str = Field(..., description="What happened, without the player's name")
    note: Optional[str] = Field(None, description="What goes beside it: the assist, his points so far")
    made: Optional[bool] = Field(None, description="Whether a shot or a free throw went in; null for any other play")
    points: int = Field(..., description="Points it scored")
    home_score: int = Field(..., description="Home score after it")
    away_score: int = Field(..., description="Away score after it")
    players: list[int] = Field(
        default_factory=list,
        description="NBA ids of everyone in it: whose play it is, the assister, the fouled. For a feed of some players' plays",
    )
    happened_at: Optional[datetime] = Field(
        None, description="When it happened, by the league's clock: puts several games' plays in one order"
    )


class GamePlaysData(ApiModel):
    """Every play of one game so far, in order."""

    game_id: str
    rev: int = Field(
        ...,
        description=(
            "Goes up by one each time the game's plays change, corrections included; 0 before the first "
            "play. The live wire's changes carry the rev they lead to"
        ),
    )
    final: bool = Field(..., description="The game is over. The league can still correct a play that night")
    plays: list[GamePlay] = Field(default_factory=list, description="Oldest first; empty when none are on record")


class GamePlaysResp(BaseResponse):
    """Response for GET /v1/games/{date}/{game_id}/plays."""

    data: Optional[GamePlaysData] = None
