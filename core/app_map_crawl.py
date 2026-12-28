"""
The mark of the app map's crawl: the frontend's workflow that opens every desk
after each deploy, signed in as the app map's account, to draw the map CV AI reads.

Two places ask for it: `core.clerk_auth` refuses any write that carries it, and
`core.tracing` leaves its requests out of ops.request_timings, because a crawl
opens a desk many times over in seconds, which is no page anybody waited for.
"""

from __future__ import annotations

from typing import Optional

from starlette.requests import Request

# The header the crawl puts on every request it lets through to the API
# (src/lib/app-map/crawl-mark.ts in the frontend). A write that carries it is
# refused whoever is signed in, so the account the crawl signs in as writes when
# a person (or autopilot) uses it, and never from the crawl. It only takes rights
# away, so it holds no secret.
APP_MAP_CRAWL_HEADER = "x-app-map-crawl"


def is_app_map_crawl(request: Optional[Request]) -> bool:
    """Whether this request comes from the app map's crawl (it carries `APP_MAP_CRAWL_HEADER`)."""
    return request is not None and APP_MAP_CRAWL_HEADER in request.headers
