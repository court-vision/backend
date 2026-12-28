"""
The browser's own timing of api requests (services/browser_timings.py).

A beacon: the frontend posts its JSON as `text/plain`, so that the browser sends it without a CORS preflight
and while a page is closing. FastAPI hands a body of that kind over unread, and the model reads it
(schemas/timings.py). Nobody waits for the answer: it is a 204 whatever was kept.
"""

from typing import Any, AsyncGenerator, Callable, Coroutine

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.routing import APIRoute

from core.rate_limit import limiter
from schemas.timings import BrowserTimings
from services import browser_timings

# A page sends one beacon every few seconds while it is busy.
BEACON_RATE_LIMIT = "60/minute"
# Bytes per beacon: as many entries as one may hold are about 10 KB.
MAX_BYTES = 32_768


class _Beacon(Request):
    """A request whose body is read no further than the cap (a chunked one has no length to go by)."""

    async def stream(self) -> AsyncGenerator[bytes, None]:
        length = self.headers.get("content-length", "")
        read = int(length) if length.isdigit() else 0
        if read <= MAX_BYTES:
            read = 0
            async for chunk in super().stream():
                read += len(chunk)
                if read > MAX_BYTES:
                    break
                yield chunk
        if read > MAX_BYTES:
            raise HTTPException(413, "a beacon is shorter than that")


class _BeaconRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_beacon(request: Request) -> Response:
            return await handle(_Beacon(request.scope, request.receive))

        return handle_beacon


router = APIRouter(prefix="/timings", tags=["Timings"], route_class=_BeaconRoute)


@router.post("/browser", status_code=204)
@limiter.limit(BEACON_RATE_LIMIT)
async def save_browser_timings(request: Request, beacon: BrowserTimings) -> None:
    """Keep the browser's timing of earlier requests. An entry that isn't one is dropped."""
    if sent := browser_timings.ours(beacon.timings):
        browser_timings.measure(sent)
        await browser_timings.store(sent)
