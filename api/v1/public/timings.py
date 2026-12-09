"""
The browser's own timing of api requests (services/browser_timings.py).

A beacon, not an API: posted by the frontend as `text/plain` so the browser
sends it without a CORS preflight and while a page is closing, answered with
204 and left out of the public docs.
"""

from fastapi import APIRouter, Request, Response

from core.rate_limit import limiter
from services import browser_timings

router = APIRouter(prefix="/timings", tags=["Timings"])

# A page sends one beacon every few seconds while it is busy.
BEACON_RATE_LIMIT = "60/minute"


async def _body(request: Request) -> bytes | None:
    """The request body, or None as soon as it passes the cap (a chunked body has no length)."""
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > browser_timings.MAX_BYTES:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > browser_timings.MAX_BYTES:
            return None
    return bytes(body)


@router.post("/browser", status_code=204, include_in_schema=False)
@limiter.limit(BEACON_RATE_LIMIT)
async def save_browser_timings(request: Request) -> Response:
    """Store the browser's timing of earlier requests; malformed entries are dropped."""
    body = await _body(request)
    if body is None:
        return Response(status_code=413)
    rows = browser_timings.parse(body)
    if rows:
        await browser_timings.store(rows)
    return Response(status_code=204)
