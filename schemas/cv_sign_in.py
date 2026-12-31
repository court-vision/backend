"""
Signing in to cv, the terminal as a program of its own (services/accounts/cv_sign_in.py).
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import Field

from schemas.common import ApiModel, BaseRequest, BaseResponse


# ---- The terminal's side ----

class CvLoginStartReq(BaseRequest):
    name: str = Field("", max_length=200, description="What the terminal calls its computer. The approve page shows it.")


class CvLoginStarted(ApiModel):
    device_code: str = Field(description="The terminal's own secret, to trade for its token. Never shown.")
    code: str = Field(description="The code the person checks on the approve page, like WDJB-MJHT.")
    url: str = Field(description="The approve page, with the code in it.")
    expires_in_seconds: int
    poll_seconds: int = Field(description="How long to wait between two asks for the token.")


class CvLoginStartResp(BaseResponse):
    data: Optional[CvLoginStarted] = None


class CvLoginClaimReq(BaseRequest):
    device_code: str = Field(min_length=1, max_length=200)


class CvLoginClaim(ApiModel):
    state: Literal["pending", "approved", "denied", "expired"]
    token: Optional[str] = Field(None, description="cv's token, once, when the login was approved.")


class CvLoginClaimResp(BaseResponse):
    data: Optional[CvLoginClaim] = None


class CvMe(ApiModel):
    email: str
    name: str = Field(description="What this terminal is called in the account's list.")
    signed_in_at: datetime


class CvMeResp(BaseResponse):
    data: Optional[CvMe] = None


# ---- The person's side, on Court Vision ----

class CvLoginWaiting(ApiModel):
    code: str
    name: str
    state: Literal["pending", "approved", "denied"]
    asked_at: datetime
    expires_at: datetime


class CvLoginWaitingResp(BaseResponse):
    data: Optional[CvLoginWaiting] = None


class CvTerminal(ApiModel):
    """A terminal signed in to the account. Never the token, which nobody can read back."""
    id: int
    name: str
    signed_in_at: datetime
    last_used_at: datetime


class CvTerminalsResp(BaseResponse):
    data: Optional[list[CvTerminal]] = None
