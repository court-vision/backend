"""
A beacon: what a page posts while it is open or closing, and nobody waits for the answer to.

The browser labels its JSON `text/plain`, so that it goes out without a CORS preflight and still does while the page
closes. FastAPI hands a body of that kind over unread, and the beacon's model reads it (schemas/beacon.py). A route says
`route_class=BeaconRoute` on its router, which caps how much of a body is read, and answers 204 whatever it kept.
"""

from typing import Any, AsyncGenerator, Callable, Coroutine

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException   # the kind FastAPI itself raises; its own is one of these

# Bytes per beacon. The longest that a page of ours sends, a hundred timings, is about 10 KB.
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


class BeaconRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_beacon(request: Request) -> Response:
            try:
                return await handle(_Beacon(request.scope, request.receive))
            except (RequestValidationError, HTTPException) as refused:
                # No body at all, or one labelled JSON that isn't: FastAPI turns it away before the model can (400 is no text)
                if isinstance(refused, HTTPException) and refused.status_code != 400:
                    raise
                return Response(status_code=204)

        return handle_beacon
