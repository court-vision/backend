from typing import Optional

from pydantic import ConfigDict, Field

from .common import ApiModel, BaseResponse, CategoryDefResp, LeagueSummary
from .handed_on import AsKept


class MatchupPeriods(ApiModel):
    """The league's weeks as last synced, which say what the provider does; empty until then."""
    model_config = ConfigDict(json_schema_serialization_defaults_required=False)

    periods: dict[str, list[int]] = Field(default_factory=dict, description="ESPN: a matchup's scoring weeks, by its number")
    period_count: Optional[int] = Field(None, description="ESPN: matchups before the playoffs. Yahoo: weeks in the season, "
                                                          "the playoffs' too")
    period_length: Optional[int] = Field(None, description="ESPN: weeks in a matchup")
    playoff_period_length: Optional[int] = Field(None, description="ESPN: weeks in a playoff round")
    playoff_team_count: Optional[int] = None
    start_week: Optional[int] = Field(None, description="Yahoo")
    end_week: Optional[int] = Field(None, description="Yahoo")
    playoff_start_week: Optional[int] = Field(None, description="Yahoo")


class LeagueDraftSettings(ApiModel):
    """ESPN's draft settings as last synced; empty until then, and for a Yahoo league."""
    model_config = ConfigDict(json_schema_serialization_defaults_required=False)

    type: Optional[str] = None
    date: Optional[int] = Field(None, description="When it starts, in milliseconds since 1970")
    pick_order: list[int] = Field(default_factory=list, description="ESPN team ids, by their place in the first round")
    time_per_selection: Optional[int] = Field(None, description="Seconds")
    keeper_count: Optional[int] = None
    auction_budget: Optional[float] = None


class LeagueDetail(LeagueSummary):
    matchup_periods: AsKept[MatchupPeriods]
    roster_slots: dict[str, int] = {}
    # Hard per-position roster caps, e.g. {"C": 4}. Unlimited positions omitted; 0 = none allowed.
    position_limits: dict[str, int] = {}
    draft_settings: AsKept[LeagueDraftSettings]
    unsupported: list[str] = []
    warnings: list[str] = []


class LeagueGetResp(BaseResponse):
    data: Optional[LeagueDetail] = None


class LeagueSyncResp(BaseResponse):
    data: Optional[LeagueSummary] = None


__all__ = ["CategoryDefResp", "LeagueSummary", "LeagueDetail", "LeagueGetResp", "LeagueSyncResp"]
