"""
A guest's own word about their key (services/guests.py). Starting as one is public (api/v1/public/guest.py).
"""

from fastapi import APIRouter, Depends

from api.deps import UserContext, get_db_user
from cv_core.errors import NotFoundError
from db.base import run_db
from schemas.common import ApiStatus
from schemas.guest import GuestForgetResp
from services import guests

router = APIRouter(prefix="/guest", tags=["guest"])


@router.delete("", response_model=GuestForgetResp, summary="Forget this league")
async def forget_guest(user: UserContext = Depends(get_db_user)) -> GuestForgetResp:
    """Delete the guest whose key this is, with their team and all that was kept for it. An account
    answers 404 GUEST_NOT_FOUND: nothing of it is touched."""
    if not await run_db("guests.forget", guests.forget, user.user_id):
        raise NotFoundError("GUEST_NOT_FOUND", "There is no guest to forget")
    return GuestForgetResp(status=ApiStatus.SUCCESS, message="Forgotten", data=True)
