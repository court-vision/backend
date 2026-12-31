"""
`cv login`, from the terminal's side (services/accounts/cv_sign_in.py): nobody is signed in yet, so both
routes are open to anyone. Starting a login gives nothing away until a person approves it on
Court Vision, and the token goes only to whoever holds the login's long code.
"""

from urllib.parse import quote

from fastapi import APIRouter, Request, Response

from core.rate_limit import limiter
from core.settings import settings
from db.base import run_db
from schemas.common import ApiStatus
from schemas.cv_sign_in import (
    CvLoginClaim,
    CvLoginClaimReq,
    CvLoginClaimResp,
    CvLoginStarted,
    CvLoginStartReq,
    CvLoginStartResp,
)
from services.accounts import cv_sign_in

router = APIRouter(prefix="/cv", tags=["cv"])

# A person starts one login at a time.
START_RATE_LIMIT = "10/minute"
# A waiting terminal asks every POLL_SECONDS; room for a few behind one address.
CLAIM_RATE_LIMIT = "120/minute"

_MESSAGES = {
    "pending": "Not approved yet",
    "approved": "Signed in",
    "denied": "The login was denied",
    "expired": "The login expired",
}


@router.post("/login", response_model=CvLoginStartResp, summary="Start signing a terminal in")
@limiter.limit(START_RATE_LIMIT)
async def start_login(request: Request, response: Response, req: CvLoginStartReq) -> CvLoginStartResp:
    """A code to show the person, the page where they approve it, and the terminal's own secret."""
    login = await run_db("cv.start_login", cv_sign_in.start, req.name)
    response.headers["Cache-Control"] = "no-store"
    return CvLoginStartResp(
        status=ApiStatus.SUCCESS,
        message="Approve the code on Court Vision",
        data=CvLoginStarted(
            device_code=login.device_code,
            code=login.code,
            url=f"{settings.frontend_url.rstrip('/')}/cv?code={quote(login.code)}",
            expires_in_seconds=int(cv_sign_in.LOGIN_LIVES.total_seconds()),
            poll_seconds=cv_sign_in.POLL_SECONDS,
        ),
    )


@router.post("/login/token", response_model=CvLoginClaimResp, summary="Trade an approved login for its token")
@limiter.limit(CLAIM_RATE_LIMIT)
async def claim_login(request: Request, response: Response, req: CvLoginClaimReq) -> CvLoginClaimResp:
    """How the login stands. Once approved it answers with the token, once, and the login is gone."""
    state, token = await run_db("cv.claim_login", cv_sign_in.claim, req.device_code)
    response.headers["Cache-Control"] = "no-store"
    return CvLoginClaimResp(status=ApiStatus.SUCCESS, message=_MESSAGES[state],
                            data=CvLoginClaim(state=state, token=token))
