"""Bounded HTTP client for the private fantasy-writer service.

fantasy-writer is the only place the ESPN transaction protocol lives; this API
is its only client, reached over Railway private networking with a bearer
token. Its messages are its own contract's (`typestry.fantasy_writer`). Its
routes (slot moves, add/drop, a waiver claim put in and one taken back) are
POSTs that ESPN takes at once, so the client **never retries**: an ambiguous timeout, or an answer that isn't
the writer's, is reported as unavailable and the caller re-reads the roster to
learn what happened (`never_sent` tells the ones that need no look).

`client_factory` exists for tests (an `httpx.AsyncClient` over a MockTransport).
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx  # noqa: TID251 fantasy-writer's client
from typestry import Route, fantasy_writer

from core.http_phases import phase_hooks
from cv_core.logging import get_correlation_id, get_logger
from core.settings import settings
from core.tracing import timed, trace_headers, waiting

UNAVAILABLE_MESSAGE = "Lineup write service unavailable — try again in a minute"

log = get_logger("fantasy_writer")


class FantasyWriterError(Exception):
    """Base: the writer answered, or failed to, without ESPN accepting the transaction."""

    def __init__(self, message: str, *, espn_status: Optional[int] = None, excerpt: Optional[str] = None,
                 espn_error_code: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.espn_status = espn_status
        self.excerpt = excerpt
        self.espn_error_code = espn_error_code


class FantasyWriterRejected(FantasyWriterError):
    """ESPN refused the transaction (locked player, ineligible slot, ...)."""


class FantasyWriterAuthRejected(FantasyWriterError):
    """ESPN answered 401/403: the stored cookies no longer authenticate."""


class FantasyWriterUnavailable(FantasyWriterError):
    """No usable answer: writer down, timeout, ESPN 5xx, bad token, or an unparseable body."""


def never_sent(exc: Optional[BaseException]) -> bool:
    """A writer outage that provably happened before the request left this process: no free writer slot, no
    connection to the writer. Anything else (a timeout, a writer 5xx) may have reached ESPN."""
    return (isinstance(exc, FantasyWriterUnavailable)
            and isinstance(exc.__cause__, (TimeoutError, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)))


@dataclass(frozen=True)
class WriterResult:
    ok: bool
    http_status: int                 # the writer's status
    espn_status: Optional[int]       # ESPN's status as relayed
    excerpt: Optional[str]
    idempotent_replay: bool = False
    claim_id: Optional[str] = None   # a claim's: ESPN's id for it


def make_client() -> httpx.AsyncClient:
    limit = settings.fantasy_writer_max_in_flight
    timeout = settings.fantasy_writer_timeout_seconds
    return httpx.AsyncClient(
        base_url=settings.fantasy_writer_url.rstrip("/"),
        timeout=httpx.Timeout(timeout, connect=min(5.0, timeout), write=min(10.0, timeout), pool=min(2.0, timeout)),
        limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
        event_hooks=phase_hooks(),
    )


client_factory: Optional[Callable[[], httpx.AsyncClient]] = None
_client: Optional[httpx.AsyncClient] = None
_capacity: Optional[asyncio.Semaphore] = None


def start_fantasy_writer_runtime() -> None:
    global _client, _capacity
    if _client is not None:
        return
    _client = make_client()
    _capacity = asyncio.Semaphore(settings.fantasy_writer_max_in_flight)
    log.info("fantasy_writer_runtime_started", max_in_flight=settings.fantasy_writer_max_in_flight,
             writes_enabled=settings.roster_writes_enabled)


async def stop_fantasy_writer_runtime() -> None:
    global _client, _capacity
    client, _client, _capacity = _client, None, None
    if client is not None:
        await client.aclose()


def _ensure_runtime() -> tuple[httpx.AsyncClient, asyncio.Semaphore]:
    if _client is None or _capacity is None:
        start_fantasy_writer_runtime()
    assert _client is not None and _capacity is not None
    return _client, _capacity


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    token = settings.fantasy_writer_token.get_secret_value() if settings.fantasy_writer_token else ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    correlation_id = get_correlation_id()
    if correlation_id:
        headers["X-Correlation-ID"] = correlation_id
    return trace_headers(headers)


def espn_error(body: fantasy_writer.WriteResponse) -> tuple[Optional[str], Optional[str]]:
    """(message, code) from a writer answer. The writer relays what it parsed as
    `espn_message` / `espn_error_code`; failing that, ESPN's own error body is JSON
    shaped {"messages": [...], "details": [{"shortMessage", "type", ...}]} and is
    read from the excerpt, so the user sees prose, never the raw dict."""
    message, code = body.get("espn_message"), body.get("espn_error_code")
    if message:
        return message, code
    excerpt = body.get("espn_body_excerpt")
    if isinstance(excerpt, str) and excerpt.lstrip().startswith("{"):
        try:
            parsed = json.loads(excerpt)
        except ValueError:
            return None, code
        # ESPN's body is not a contract: every field is checked before it is indexed,
        # or a malformed one would raise here and mask the rejection we are describing.
        details = parsed.get("details")
        first = details[0] if isinstance(details, list) and details and isinstance(details[0], dict) else {}
        messages = parsed.get("messages")
        candidates = [first.get("shortMessage"), first.get("message")]
        if isinstance(messages, list):
            candidates.extend(messages)
        message = next((c.strip() for c in candidates if isinstance(c, str) and c.strip()), None)
        kind = first.get("type")
        return message, (code or (kind if isinstance(kind, str) else None))
    if isinstance(excerpt, str) and excerpt.strip() and len(excerpt) <= 200:
        return excerpt.strip(), code  # a short plain-text body is still ESPN's own words
    return None, code


def _read(route: Route[Any, fantasy_writer.WriteResponse], response: httpx.Response) -> fantasy_writer.WriteResponse:
    """What the writer says came of the write, whatever its status. A body that isn't its answer (a refused token, a
    proxy's page) says nothing about the write: not ok, and no more."""
    try:
        return route.read(response.content)
    except ValueError as exc:
        log.warning("fantasy_writer_answer_unread", path=route.path, status_code=response.status_code,
                    error=type(exc).__name__)
        return {"ok": False}


async def apply_lineup(payload: fantasy_writer.LineupWriteRequest) -> WriterResult:
    """POST one lineup transaction (`moves`). Exactly one attempt; the body never appears in logs."""
    return await _post(fantasy_writer.ESPN_LINEUP, payload, item_count=len(payload["moves"]),
                       rejected_default="ESPN rejected the lineup change",
                       refused_default="The writer refused the moves")


async def apply_transaction(payload: fantasy_writer.TransactionWriteRequest) -> WriterResult:
    """POST one add/drop transaction: the lineup envelope with `add_player_id` /
    `drop_player_id` (at least one) in place of `moves`. Same answers, same one attempt."""
    item_count = sum(1 for key in ("add_player_id", "drop_player_id") if payload.get(key))
    return await _post(fantasy_writer.ESPN_TRANSACTION, payload, item_count=item_count,
                       rejected_default="ESPN rejected the change",
                       refused_default="The writer refused the change")


async def apply_claim(payload: fantasy_writer.ClaimWriteRequest) -> WriterResult:
    """POST one waiver claim. ESPN taking it means that it waits for ESPN's run of the day, not that it is won."""
    return await _post(fantasy_writer.ESPN_CLAIM, payload, item_count=2 if payload.get("drop_player_id") else 1,
                       rejected_default="ESPN rejected the claim",
                       refused_default="The writer refused the claim")


async def cancel_claim(payload: fantasy_writer.ClaimCancelRequest) -> WriterResult:
    """POST one waiver claim's cancel."""
    return await _post(fantasy_writer.ESPN_CLAIM_CANCEL, payload, item_count=1,
                       rejected_default="ESPN rejected taking the claim back",
                       refused_default="The writer refused taking the claim back")


async def _post[Takes](route: Route[Takes, fantasy_writer.WriteResponse], payload: Takes, *, item_count: int,
                       rejected_default: str, refused_default: str) -> WriterResult:
    client, capacity = _ensure_runtime()
    try:
        with waiting("fantasy_writer slot"):
            await asyncio.wait_for(capacity.acquire(), settings.provider_queue_timeout_seconds)
    except asyncio.TimeoutError as exc:
        log.warning("fantasy_writer_capacity_timeout", max_in_flight=settings.fantasy_writer_max_in_flight)
        raise FantasyWriterUnavailable(UNAVAILABLE_MESSAGE) from exc

    started = time.perf_counter()
    try:
        with timed("fantasy_writer", f"POST fantasy_writer {route.path}"):
            if client_factory is not None:
                async with client_factory() as test_client:
                    response = await test_client.post(route.path, json=payload, headers=_headers())
            else:
                response = await client.post(route.path, json=payload, headers=_headers())
    except httpx.RequestError as exc:
        log.error("fantasy_writer_request_failed", path=route.path, error=type(exc).__name__, detail=str(exc),
                  move_count=item_count)
        raise FantasyWriterUnavailable(UNAVAILABLE_MESSAGE) from exc
    finally:
        capacity.release()

    body = _read(route, response)
    espn_status = body.get("http_status")
    excerpt = body.get("espn_body_excerpt")
    log.info(
        "fantasy_writer_request",
        path=route.path,
        status_code=response.status_code,
        espn_status=espn_status,
        error_code=body.get("error_code"),
        move_count=item_count,
        idempotent_replay=bool(body.get("idempotent_replay")),
        elapsed_ms=round((time.perf_counter() - started) * 1000),
    )

    if response.status_code == 200 and body.get("ok"):
        return WriterResult(True, response.status_code, espn_status, excerpt, bool(body.get("idempotent_replay")),
                            body.get("claim_id"))
    if response.status_code == 409:
        message, code = espn_error(body)
        raise FantasyWriterRejected(message or rejected_default, espn_status=espn_status,
                                    excerpt=excerpt, espn_error_code=code)
    if response.status_code == 403:
        raise FantasyWriterAuthRejected("ESPN no longer accepts the stored credentials", espn_status=espn_status, excerpt=excerpt)
    if response.status_code == 422:
        raise FantasyWriterRejected(body.get("detail") or refused_default, espn_status=None, excerpt=excerpt)
    raise FantasyWriterUnavailable(UNAVAILABLE_MESSAGE, espn_status=espn_status, excerpt=excerpt)
