"""
Signing in to the iPhone app (services/accounts/app_sign_in.py).
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import Field

from schemas.common import ApiModel, BaseRequest, BaseResponse


# How the page's code gets back to the app
Door = Literal["link", "scheme"]


# ---- The person's side, on Court Vision ----

class AppSignInReq(BaseRequest):
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", description="The app's secret as RFC 7636 hashes it (S256).")
    name: str = Field("", max_length=200, description="What the app calls its phone. The page and the account's list show it.")
    door: Door = Field("scheme", description="The way back the app asked for: `link`, an address of the website that iOS gives to our "
                                             "app alone, or `scheme`, which any app can claim. Only `link` ends in a key that may move.")


class AppSignInAllowed(ApiModel):
    return_to: str = Field(description="The app's own address with the code in it, for the page to go to at once.")


class AppSignInAllowedResp(BaseResponse):
    data: Optional[AppSignInAllowed] = None


class AppPhone(ApiModel):
    """A phone signed in to the account. Never its key, which nobody can read back."""
    id: int
    name: str
    signed_in_at: datetime
    last_used_at: datetime


class AppPhonesResp(BaseResponse):
    data: Optional[list[AppPhone]] = None


# ---- The app's side ----

class AppKeyReq(BaseRequest):
    code: str = Field(min_length=1, max_length=200, description="The code the page came back with.")
    secret: str = Field(min_length=43, max_length=128, description="What the app made before it opened the page.")


class AppMe(ApiModel):
    """The account a phone is signed in to."""
    user_id: int
    email: str
    name: str = Field(description="What this phone is called in the account's list.")
    signed_in_at: datetime
    may_move: bool = Field(False, description="Whether this phone can change a team. Which it can is settled as it signs in.")


class AppMeResp(BaseResponse):
    data: Optional[AppMe] = None


class AppKey(ApiModel):
    key: str = Field(description="The app's key, once. It goes in the phone's Keychain.")


class AppKeyResp(BaseResponse):
    data: Optional[AppKey] = None
