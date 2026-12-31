from typing import Optional

from fastapi import APIRouter, Depends, Query

from api.deps import signed_in_user
from schemas.breakout import BreakoutResp
from services.numbers.breakout_service import BreakoutService


router = APIRouter(prefix="/streamers", tags=["Streamers"])


@router.get("/breakout", response_model=BreakoutResp)
async def get_breakout_streamers(
    limit: int = Query(default=20, ge=1, le=50, description="Maximum candidates to return"),
    team: Optional[str] = Query(default=None, description="Filter by NBA team abbreviation (e.g. LAL, BOS)"),
    _: dict = Depends(signed_in_user),
) -> BreakoutResp:
    """Return breakout streamer candidates for logged-in Court Vision users, and for guests."""
    return await BreakoutService.get_breakout_candidates(
        limit=limit,
        team_filter=team.upper() if team else None,
    )
