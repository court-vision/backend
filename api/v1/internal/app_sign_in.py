"""
Signing in to the iPhone app, from the person's side, and the phones signed in to their account
(services/accounts/app_sign_in.py). All of it takes a Clerk session, but for `/app/me`, which the app calls with its
own key: a phone can't let another one in (core/app_keys.py).
"""

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Path, Request, Response

from api.deps import UserContext, get_db_user
from cv_core.errors import NotFoundError
from db.base import run_db
from schemas.app_sign_in import AppMe, AppMeResp, AppPhone, AppPhonesResp, AppSignInAllowed, AppSignInAllowedResp, AppSignInReq
from schemas.common import ApiStatus, BaseResponse
from services.accounts import app_sign_in, cv_sign_in

router = APIRouter(prefix="/app", tags=["app"])


@router.post("/sign-ins", response_model=AppSignInAllowedResp)
async def allow_app(req: AppSignInReq, response: Response, user: UserContext = Depends(get_db_user)) -> AppSignInAllowedResp:
    """Let the app that made this challenge in to the caller's account."""
    code = await run_db("app.allow", app_sign_in.allow, user.user_id, req.challenge, req.name)
    response.headers["Cache-Control"] = "no-store"
    return AppSignInAllowedResp(
        status=ApiStatus.SUCCESS, message="Go back to the app",
        data=AppSignInAllowed(return_to=f"{app_sign_in.RETURN_ADDRESS}?{urlencode({'code': code})}"),
    )


@router.get("/phones", response_model=AppPhonesResp)
async def list_phones(user: UserContext = Depends(get_db_user)) -> AppPhonesResp:
    """The phones signed in to the caller's account, the newest first."""
    rows = await run_db("app.list_phones", cv_sign_in.tokens, user.user_id, "app")
    return AppPhonesResp(
        status=ApiStatus.SUCCESS, message="Phones",
        data=[AppPhone(id=t.id, name=t.name, signed_in_at=t.created_at, last_used_at=t.last_used_at) for t in rows],
    )


@router.delete(
    "/phones/{phone_id}", response_model=BaseResponse,
    responses={404: {"description": "Not one of the caller's phones (CV_TOKEN_NOT_FOUND)"}},
)
async def revoke_phone(phone_id: int = Path(..., gt=0), user: UserContext = Depends(get_db_user)) -> BaseResponse:
    """Sign a phone out. Its next call is refused."""
    await run_db("app.revoke_phone", cv_sign_in.revoke, phone_id, user.user_id, "app")
    return BaseResponse(status=ApiStatus.SUCCESS, message="Signed out")


def _this_phone(request: Request, user: UserContext = Depends(get_db_user)) -> tuple[int, int]:
    """The calling phone's key id and its user's id. A browser session is no phone."""
    key_id = getattr(request.state, "app_key_id", None)
    if key_id is None:
        raise NotFoundError("NOT_THE_APP", "Only the app has this")
    return key_id, user.user_id


@router.get("/me", response_model=AppMeResp)
async def who_is_signed_in(phone: tuple[int, int] = Depends(_this_phone)) -> AppMeResp:
    """The account this phone is signed in to."""
    found = await run_db("app.me", cv_sign_in.me, phone[0])
    if found is None:   # ended since the key was checked
        raise NotFoundError("CV_TOKEN_NOT_FOUND", "That phone is already signed out")
    key, email = found
    return AppMeResp(status=ApiStatus.SUCCESS, message="Signed in",
                     data=AppMe(user_id=phone[1], email=email, name=key.name, signed_in_at=key.created_at))


@router.delete("/me", response_model=BaseResponse)
async def sign_out_app(phone: tuple[int, int] = Depends(_this_phone)) -> BaseResponse:
    """Sign this phone out."""
    await run_db("app.sign_out", cv_sign_in.revoke, *phone, "app")
    return BaseResponse(status=ApiStatus.SUCCESS, message="Signed out")
