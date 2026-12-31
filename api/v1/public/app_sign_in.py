"""
Signing in to the iPhone app, from the app's side (services/accounts/app_sign_in.py): it has no key yet, so the route is
open to anyone. What it takes is a code that a signed-in person's page was given, and the secret it was given for.
"""

from fastapi import APIRouter, Request, Response

from core.rate_limit import limiter
from cv_core.errors import AuthenticationError
from db.base import run_db
from schemas.app_sign_in import AppKey, AppKeyReq, AppKeyResp
from schemas.common import ApiStatus
from services.accounts import app_sign_in

router = APIRouter(prefix="/app", tags=["app"])

# A person signs in once. Room for a few behind one address.
KEY_RATE_LIMIT = "20/minute"


@router.post(
    "/key", response_model=AppKeyResp, summary="Trade a sign-in's code for the app's key",
    responses={401: {"description": "The code is spent or expired, or the secret isn't its own (APP_SIGN_IN_EXPIRED)"}},
)
@limiter.limit(KEY_RATE_LIMIT)
async def trade_app_code(request: Request, response: Response, req: AppKeyReq) -> AppKeyResp:
    """The app's key, once. The code is spent by this call whatever the answer."""
    key = await run_db("app.trade", app_sign_in.trade, req.code, req.secret)
    if key is None:
        raise AuthenticationError("APP_SIGN_IN_EXPIRED", "That sign-in has expired. Try again.")
    response.headers["Cache-Control"] = "no-store"
    return AppKeyResp(status=ApiStatus.SUCCESS, message="Signed in", data=AppKey(key=key))
