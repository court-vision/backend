"""Bounded HTTP client for the private SQLMate service.

Only the explicit API proxy routes call this module. SQLMate has no public
domain; browsers reach it through Court Vision's API, which supplies public
rate limiting and authenticated boundaries for user-table operations.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

import httpx  # noqa: TID251 sqlmate's client

from cv_core.errors import ServiceUnavailableError
from core.http_phases import phase_hooks
from cv_core.logging import get_correlation_id, get_logger
from core.settings import settings
from core.tracing import timed, trace_headers, waiting

UNAVAILABLE_MESSAGE = "Query builder service unavailable — try again in a minute"

# Railway stops sqlmate when nobody has asked it anything for a while. The request that wakes it is refused, because its
# server listens some seconds later (ten at the most, in a day of logs), so a refused one is sent again after each of
# these many seconds.
WAKING_S = (1.0, 2.0, 3.0, 4.0)

_client: Optional[httpx.AsyncClient] = None
_capacity: Optional[asyncio.Semaphore] = None


def make_client() -> httpx.AsyncClient:
    limit = settings.sqlmate_max_in_flight
    return httpx.AsyncClient(
        base_url=settings.sqlmate_internal_url.rstrip("/"),
        timeout=httpx.Timeout(
            settings.sqlmate_timeout_seconds,
            connect=min(5.0, settings.sqlmate_timeout_seconds),
            write=min(10.0, settings.sqlmate_timeout_seconds),
            pool=min(2.0, settings.sqlmate_timeout_seconds),
        ),
        limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
        event_hooks=phase_hooks(),
    )


def start_sqlmate_runtime() -> None:
    global _client, _capacity
    if _client is not None:
        return
    _client = make_client()
    _capacity = asyncio.Semaphore(settings.sqlmate_max_in_flight)
    get_logger("sqlmate").info(
        "sqlmate_runtime_started",
        max_in_flight=settings.sqlmate_max_in_flight,
        queue_timeout_s=settings.provider_queue_timeout_seconds,
    )


async def stop_sqlmate_runtime() -> None:
    global _client, _capacity
    client, _client, _capacity = _client, None, None
    if client is not None:
        await client.aclose()


def _ensure_runtime() -> tuple[httpx.AsyncClient, asyncio.Semaphore]:
    if _client is None or _capacity is None:
        start_sqlmate_runtime()
    assert _client is not None and _capacity is not None
    return _client, _capacity


async def _asked(client: httpx.AsyncClient, method: str, path: str, **sent: Any) -> httpx.Response:
    """sqlmate's answer, waiting for it to wake up. Only a connection that never opened is tried again: it carried
    nothing, so nothing can run twice."""
    for pause in WAKING_S:
        try:
            return await client.request(method, path, **sent)
        except httpx.ConnectError:
            await asyncio.sleep(pause)  # noqa: TID251 sqlmate sleeps while nobody uses it, and takes a moment to wake
    return await client.request(method, path, **sent)


async def proxy_request(
    method: str,
    path: str,
    *,
    json: Any = None,
    params: Optional[dict[str, str]] = None,
    authorization: Optional[str] = None,
) -> httpx.Response:
    """Send one allow-listed proxy request. What reached sqlmate is never sent twice."""
    client, capacity = _ensure_runtime()
    try:
        with waiting("sqlmate slot"):
            await asyncio.wait_for(capacity.acquire(), settings.provider_queue_timeout_seconds)
    except asyncio.TimeoutError as exc:
        get_logger("sqlmate").warning(
            "sqlmate_capacity_timeout",
            max_in_flight=settings.sqlmate_max_in_flight,
            queue_timeout_s=settings.provider_queue_timeout_seconds,
        )
        raise ServiceUnavailableError("SQLMATE_UNAVAILABLE", UNAVAILABLE_MESSAGE) from exc

    headers = {"Accept": "application/json"}
    correlation_id = get_correlation_id()
    if correlation_id:
        headers["X-Correlation-ID"] = correlation_id
    if authorization:
        headers["Authorization"] = authorization

    started = time.perf_counter()
    try:
        with timed("sqlmate", f"{method} sqlmate"):
            response = await _asked(client, method, path, json=json, params=params,
                                    headers=trace_headers(headers))
    except httpx.RequestError as exc:
        get_logger("sqlmate").error(
            "sqlmate_request_failed",
            method=method,
            path=path,
            error=type(exc).__name__,
            detail=str(exc),
        )
        raise ServiceUnavailableError("SQLMATE_UNAVAILABLE", UNAVAILABLE_MESSAGE) from exc
    finally:
        capacity.release()

    get_logger("sqlmate").info(
        "sqlmate_request",
        method=method,
        path=path,
        status_code=response.status_code,
        elapsed_ms=round((time.perf_counter() - started) * 1000),
    )
    return response
