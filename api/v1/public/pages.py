"""
The website's pages, saying that they were opened and how fast they were (services/measures/page_metrics.py): a beacon
(core/beacon.py), read by its model (schemas/pages.py). Nobody waits for the answer: it is a 204 whatever was kept.
"""

from fastapi import APIRouter, Request

from core import visitors
from core.beacon import BeaconRoute
from core.rate_limit import limiter
from core.settings import settings
from schemas.pages import PagesSeen
from services.measures import page_metrics

# A page is one or two beacons. The day's limit is for whoever would fill the table, and leaves room for the many
# phones behind one address of their carrier.
SEEN_RATE_LIMIT = "60/minute;2000/day"
# Where the website is. A preview of a change is none of its visits, and neither is somebody's own copy.
WEBSITE = frozenset({"https://www.courtvision.dev", "https://courtvision.dev"})

router = APIRouter(prefix="/pages", tags=["Pages"], route_class=BeaconRoute)


def _counts(request: Request) -> bool:
    """Whether a person on the website sent it. Off Railway any page will do, so that it can be tried."""
    if settings.railway_environment_name and request.headers.get("origin") not in WEBSITE:
        return False
    return not visitors.is_a_program(request)


@router.post("/seen", status_code=204)
@limiter.limit(SEEN_RATE_LIMIT)
async def save_pages_seen(request: Request, beacon: PagesSeen) -> None:
    """Count a page that was opened, and keep how fast the pages were. Who it was is never kept."""
    if _counts(request):
        page_metrics.measure(beacon, visitors.code_of(request))
