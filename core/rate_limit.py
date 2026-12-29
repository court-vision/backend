"""
Rate limiting for Court Vision public API.

Uses slowapi to enforce request limits:
- Public endpoints: 100 requests/minute
- API Key endpoints: 1000 requests/minute
"""

import time
from ipaddress import IPv6Address, IPv6Network, ip_address
from typing import Optional

from fastapi import Request, Response
from limits import RateLimitItem, parse
from limits.storage import MemoryStorage, storage_from_string
from limits.strategies import FixedWindowRateLimiter
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from cv_core.errors import RATE_LIMITED_CODE, AppError
from cv_core.logging import get_logger
from core.middleware import error_json_response
from core.settings import settings
from schemas.common import ApiStatus

log = get_logger("rate_limit")

# Railway's edge puts the visitor's address here and overwrites whatever the caller sent.
VISITOR_ADDRESS_HEADER = "X-Real-IP"


def _one_visitor(address: str) -> Optional[str]:
    """The address a quota is counted by, or None when it isn't one. A home or a phone holds a
    whole IPv6 /64 and can send from any address in it, so the /64 counts as one visitor."""
    try:
        ip = ip_address(address.strip())
    except ValueError:
        return None
    if not isinstance(ip, IPv6Address):
        return str(ip)
    return str(ip.ipv4_mapped or IPv6Network((int(ip), 64), strict=False))


def _is_ipv4(address: str) -> bool:
    try:
        return ip_address(address).version == 4
    except ValueError:
        return False


def visitor_address(request: Request) -> str:
    """
    Who is asking. On Railway the public's end of the socket is Railway's own proxy, the same
    for everybody, so its header names the visitor. Only the proxy is believed: it comes over
    IPv4 (serve.py) and sends the header once. A call over the private network, which is IPv6,
    counts by its socket whatever it says, and so does every call off Railway.
    """
    socket = get_remote_address(request)
    if settings.railway_environment_name and _is_ipv4(socket):
        named = request.headers.getlist(VISITOR_ADDRESS_HEADER)
        visitor = _one_visitor(named[0]) if len(named) == 1 else None
        if visitor:
            return visitor
    return socket


def get_rate_limit_key(request: Request) -> str:
    """
    Use a verified key identity on protected routes; otherwise use the visitor's address.

    Public routes do not authenticate X-API-Key. Trusting that header here lets
    anonymous callers reset their quota by sending a different string each time.
    """
    identity = getattr(request.state, "api_key_identity", None)
    if identity:
        return f"api_key:{identity}"
    return visitor_address(request)


# How long a count may wait for Redis. The routes' limiter counts on the event loop, so every other request waits with it.
REDIS_WAIT_S = 1.0
_WAITS: dict[str, float | str | bool] = {"socket_connect_timeout": REDIS_WAIT_S, "socket_timeout": REDIS_WAIT_S}


def make_limiter(storage_uri: str) -> Limiter:
    """The routes' limiter. While Redis can't be reached each worker counts for itself, so a visitor may have a worker's
    quota from each. The limiter looks again for Redis about six times a minute, on somebody's request."""
    return Limiter(
        key_func=get_rate_limit_key,
        storage_uri=storage_uri,
        storage_options=_WAITS,
        in_memory_fallback_enabled=True,
        key_prefix="courtvision",
    )


# Redis is mandatory in deployed Railway environments (validated by Settings).
# The memory backend remains convenient for local development and isolated tests.
_STORAGE = settings.rate_limit_storage_uri.get_secret_value() if settings.rate_limit_storage_uri else "memory://"
limiter = make_limiter(_STORAGE)


async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> Response:
    """429 in the standard envelope (`error_code: RATE_LIMITED`, correlation headers)."""
    return error_json_response(
        request,
        status_code=429,
        api_status=ApiStatus.RATE_LIMITED,
        error_code=RATE_LIMITED_CODE,
        message=f"Rate limit exceeded: {exc.detail}",
        headers={"Retry-After": str(exc.limit.limit.get_expiry())},
    )


# Rate limit constants for easy reference
PUBLIC_RATE_LIMIT = "100/minute"
SQLMATE_QUERY_RATE_LIMIT = "30/minute"
API_KEY_RATE_LIMIT = "1000/minute"

# A guest's calls to the routes accounts use (core/guests.py). Counted by visitor, not by key: anybody can
# have another key. A press on the Week desk is one or two calls, and an open desk makes a dozen at once.
_GUEST = parse("300/minute")
_GUEST_LANE_PLAN = parse("30/minute")


class GuestCounts:
    """What each visitor has had. While Redis can't be reached this worker counts for itself, as the routes' limiter does,
    and a guest's call asks Redis again once `REST_S` is over. That limiter looks for Redis only on its own routes."""

    REST_S = 10.0

    def __init__(self, storage_uri: str) -> None:
        self._redis = FixedWindowRateLimiter(storage_from_string(storage_uri, **_WAITS))
        self._here = FixedWindowRateLimiter(MemoryStorage())
        self._redis_from = 0.0      # by the monotonic clock

    def hit(self, limit: RateLimitItem, name: str, visitor: str) -> bool:
        """Count one; False once the limit is reached. Blocking."""
        counted = (limit, "courtvision", name, visitor)
        if time.monotonic() >= self._redis_from:
            try:
                return self._redis.hit(*counted)
            except Exception as exc:
                self._redis_from = time.monotonic() + self.REST_S
                log.warning("guest_calls_counted_here", error=type(exc).__name__)
        return self._here.hit(*counted)


guest_counts = GuestCounts(_STORAGE)


def count_guest_call(request: Request, *, lane_plan: bool) -> None:
    """Count one, and refuse it (429) once the visitor has had the minute's. Blocking (Redis)."""
    visitor = visitor_address(request)
    for limit, name in ((_GUEST, "guest"), *(((_GUEST_LANE_PLAN, "guest-lane-plan"),) if lane_plan else ())):
        if not guest_counts.hit(limit, name, visitor):
            raise AppError(RATE_LIMITED_CODE, "Too many requests. Try again in a minute.", status_code=429,
                           api_status=ApiStatus.RATE_LIMITED, log_level="info")
