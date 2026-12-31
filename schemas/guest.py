"""
Looking at a league without an account (services/accounts/guests.py).
"""

from typing import Optional

from pydantic import Field

from schemas.common import ApiModel, BaseRequest, BaseResponse


class GuestLeagueTeam(ApiModel):
    espn_team_id: int = Field(description="The team's number in its ESPN league")
    name: str


class GuestLeague(ApiModel):
    league_id: int = Field(description="The league's number at ESPN")
    name: str
    teams: list[GuestLeagueTeam]


class GuestLeagueResp(BaseResponse):
    data: Optional[GuestLeague] = None


class GuestStartReq(BaseRequest):
    league_id: int = Field(gt=0, le=2**31 - 1, description="The league's number at ESPN")
    espn_team_id: int = Field(ge=0, le=2**31 - 1, description="The visitor's team in it")


class GuestStarted(ApiModel):
    token: str = Field(description="The guest's key, sent as a bearer token from now on. Handed over once.")
    team_id: int = Field(description="The team as Court Vision keeps it, for every route that takes one")
    idle_days: int = Field(description="Unused for this many days, the key ends and what was kept is deleted")


class GuestStartResp(BaseResponse):
    data: Optional[GuestStarted] = None


class GuestForgetResp(BaseResponse):
    data: Optional[bool] = None
