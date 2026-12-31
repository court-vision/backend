"""
`cv login`, from the person's side, and the terminals signed in to their account
(services/accounts/cv_sign_in.py). All of it takes a Clerk session, but for `/cv/me`, which a terminal
calls with its own token: a terminal can't approve another one (core/cv_tokens.py).
"""

from fastapi import APIRouter, Depends, Path, Request

from api.deps import UserContext, get_db_user
from cv_core.errors import NotFoundError
from db.base import run_db
from db.models.cv_sign_in import CvLogin
from schemas.common import ApiStatus, BaseResponse
from schemas.cv_sign_in import (
    CvLoginWaiting,
    CvLoginWaitingResp,
    CvMe,
    CvMeResp,
    CvTerminal,
    CvTerminalsResp,
)
from services.accounts import cv_sign_in

router = APIRouter(prefix="/cv", tags=["cv"])

_CODE = Path(..., max_length=20, description="The short code the terminal shows, like WDJB-MJHT")
_GONE = {404: {"description": "The code expired, was used, or somebody else answered it (CV_LOGIN_NOT_FOUND)"}}


def _waiting(login: CvLogin, message: str) -> CvLoginWaitingResp:
    return CvLoginWaitingResp(
        status=ApiStatus.SUCCESS,
        message=message,
        data=CvLoginWaiting(code=login.code, name=login.name, state=login.status,
                            asked_at=login.created_at, expires_at=login.expires_at),
    )


@router.get("/logins/{code}", response_model=CvLoginWaitingResp, responses=_GONE)
async def get_login(code: str = _CODE, user: UserContext = Depends(get_db_user)) -> CvLoginWaitingResp:
    """The terminal that shows this code, for its person to check before they approve it."""
    return _waiting(await run_db("cv.look_up_login", cv_sign_in.look_up, code, user.user_id), "Login")


@router.post("/logins/{code}/approve", response_model=CvLoginWaitingResp, responses=_GONE)
async def approve_login(code: str = _CODE, user: UserContext = Depends(get_db_user)) -> CvLoginWaitingResp:
    """Sign that terminal in to the caller's account."""
    return _waiting(await run_db("cv.approve_login", cv_sign_in.answer, code, user.user_id, True), "Approved")


@router.post("/logins/{code}/deny", response_model=CvLoginWaitingResp, responses=_GONE)
async def deny_login(code: str = _CODE, user: UserContext = Depends(get_db_user)) -> CvLoginWaitingResp:
    """Turn that terminal away."""
    return _waiting(await run_db("cv.deny_login", cv_sign_in.answer, code, user.user_id, False), "Denied")


@router.get("/terminals", response_model=CvTerminalsResp)
async def list_terminals(user: UserContext = Depends(get_db_user)) -> CvTerminalsResp:
    """The terminals signed in to the caller's account, the newest first."""
    rows = await run_db("cv.list_terminals", cv_sign_in.tokens, user.user_id)
    return CvTerminalsResp(
        status=ApiStatus.SUCCESS,
        message="Terminals",
        data=[CvTerminal(id=t.id, name=t.name, signed_in_at=t.created_at, last_used_at=t.last_used_at) for t in rows],
    )


@router.delete(
    "/terminals/{terminal_id}", response_model=BaseResponse,
    responses={404: {"description": "Not one of the caller's terminals (CV_TOKEN_NOT_FOUND)"}},
)
async def revoke_terminal(terminal_id: int = Path(..., gt=0), user: UserContext = Depends(get_db_user)) -> BaseResponse:
    """Sign a terminal out. Its next call is refused."""
    await run_db("cv.revoke_terminal", cv_sign_in.revoke, terminal_id, user.user_id)
    return BaseResponse(status=ApiStatus.SUCCESS, message="Signed out")


def _this_terminal(request: Request, user: UserContext = Depends(get_db_user)) -> tuple[int, int]:
    """The calling terminal's token id and its user's id. A browser session is no terminal."""
    token_id = getattr(request.state, "cv_token_id", None)
    if token_id is None:
        raise NotFoundError("NOT_A_TERMINAL", "Only a terminal signed in with cv login has this")
    return token_id, user.user_id


@router.get("/me", response_model=CvMeResp)
async def whoami(terminal: tuple[int, int] = Depends(_this_terminal)) -> CvMeResp:
    """`cv whoami`: the account this terminal is signed in to."""
    found = await run_db("cv.whoami", cv_sign_in.me, terminal[0])
    if found is None:   # revoked since the token was checked
        raise NotFoundError("CV_TOKEN_NOT_FOUND", "That terminal is already signed out")
    token, email = found
    return CvMeResp(status=ApiStatus.SUCCESS, message="Signed in",
                    data=CvMe(email=email, name=token.name, signed_in_at=token.created_at))


@router.delete("/me", response_model=BaseResponse)
async def log_out(terminal: tuple[int, int] = Depends(_this_terminal)) -> BaseResponse:
    """`cv logout`: sign this terminal out."""
    await run_db("cv.log_out", cv_sign_in.revoke, *terminal)
    return BaseResponse(status=ApiStatus.SUCCESS, message="Signed out")
