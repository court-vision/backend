"""
The move ledger (league.move_outcomes): every add and drop a league's teams made and
what each earned afterwards, scored with the league's own scoring. Read by the AI
desk's "How moves went" and by Dime's `get_move_outcomes`; rebuilt nightly by the
data platform's `move_ledger` pipeline.
"""

from typing import Literal, Optional

from pydantic import ConfigDict, Field
from typestry import features

from schemas.common import ApiModel, BaseResponse
from schemas.handed_on import AsKept, beside

MoveSource = Literal["you", "scheduled", "lane", "dime", "outside"]
MoveScope = Literal["team", "league"]


class MoveOutcomePlayer(ApiModel):
    player_id: Optional[int] = None              # NBA id; None when nba.players has no match
    name: Optional[str] = None


class MoveWindows(ApiModel):
    """What a move earned, as the rebuild stored it: the day it counted, the rest of that matchup and two weeks."""
    model_config = beside(features.LedgerWindows)

    held_through: Optional[str] = Field(description="The last day the added player was still on the team (YYYY-MM-DD)")
    through: Optional[str] = Field(None, description=(
        "The team's last stored day that the rebuild read: he is still held when `held_through` reached it (YYYY-MM-DD). "
        "Not on a move of a league that was last rebuilt before December 15, 2026"))


class MoveForecast(ApiModel):
    """What the proposal the move was sent from projected. Its other fields are the proposal's kind's own."""
    model_config = ConfigDict(extra="allow", json_schema_serialization_defaults_required=False)

    change: Optional[float] = Field(None, description="Points, or categories in a category league")
    scoring: Optional[str] = None


class MoveOutcome(ApiModel):
    move_id: int
    date: str                                    # the first day the move counted (YYYY-MM-DD)
    team_name: str
    mine: bool                                   # the asking team's move (else a rival's)
    source: MoveSource
    add: Optional[MoveOutcomePlayer] = None
    drop: Optional[MoveOutcomePlayer] = None
    paired: bool
    windows: AsKept[MoveWindows]
    forecast: AsKept[Optional[MoveForecast]] = None     # a Dime proposal's projection, beside the result
    reason: Optional[str] = None


class MoveSourceSummary(ApiModel):
    source: MoveSource
    moves: int
    settled: int                                 # moves whose two weeks are complete
    net_points: Optional[float] = None           # points leagues: the settled moves' summed net
    ahead: Optional[int] = None
    behind: Optional[int] = None
    categories_won: Optional[int] = None         # category leagues: over the settled moves
    categories_lost: Optional[int] = None


class MoveOutcomeListData(ApiModel):
    team_id: int
    scope: MoveScope
    format: Literal["points", "categories"]
    total: int                                   # moves matched (moves holds at most `limit`)
    moves: list[MoveOutcome]
    summary: list[MoveSourceSummary]


class MoveOutcomeListResp(BaseResponse):
    data: Optional[MoveOutcomeListData] = None
