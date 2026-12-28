"""
The browser's own timing of api requests (services/browser_timings.py): a beacon (core/beacon.py), read by its model
(schemas/timings.py). Nobody waits for the answer: it is a 204 whatever was kept.
"""

from fastapi import APIRouter, Request

from core.beacon import BeaconRoute
from core.rate_limit import limiter
from schemas.timings import BrowserTimings
from services import browser_timings

# A page sends one beacon every few seconds while it is busy.
BEACON_RATE_LIMIT = "60/minute"

router = APIRouter(prefix="/timings", tags=["Timings"], route_class=BeaconRoute)


@router.post("/browser", status_code=204)
@limiter.limit(BEACON_RATE_LIMIT)
async def save_browser_timings(request: Request, beacon: BrowserTimings) -> None:
    """Keep the browser's timing of earlier requests. An entry that isn't one is dropped."""
    if sent := browser_timings.ours(beacon.timings):
        browser_timings.measure(sent)
        await browser_timings.store(sent)
