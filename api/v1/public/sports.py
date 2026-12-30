"""The sports people can add a team of: their slots, positions, stats and lineup days, from cv-core's one table."""

from fastapi import APIRouter, Response

from cv_core.sports.table import table_of
from schemas.common import ApiStatus
from schemas.sports import SportsResp, SportTable
from services import sports

router = APIRouter(prefix="/sports", tags=["Sports"])


def tables() -> list[SportTable]:
    return [SportTable.model_validate(table_of(sport)) for sport in sports.ON_OFFER]


@router.get("", response_model=SportsResp)
async def list_sports(response: Response) -> SportsResp:
    """Every sport people can add a team of. It changes only with a release, so it may be kept a while."""
    response.headers["Cache-Control"] = "public, max-age=3600"
    return SportsResp(status=ApiStatus.SUCCESS, message="Sports fetched", data=tables())
