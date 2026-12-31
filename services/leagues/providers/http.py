"""Bounded asynchronous HTTP boundary for ESPN, Yahoo, and NBA providers."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import httpx  # noqa: TID251 ESPN's and Yahoo's client
import orjson
import sentry_sdk

from cv_core.errors import AppError, BadRequestError, ProviderAuthError, ProviderError, ProviderTimeout
from metrics_client import metric, often, over
from core import guests
from core.http_phases import mark_shared, phase_hooks
from core.inflight import InFlight, provider_write, write_epoch
from cv_core.logging import get_logger
from cv_core.resilience import ClientError, NetworkError, RateLimitError, ServerError
from core.settings import settings
from core.telemetry import scrub_string
from core.tracing import timed, waiting
from utils.constants import PROVIDER_AUTH_MESSAGES, PROVIDER_AUTH_MISSING_MESSAGES

BAD_RESPONSE_CODE = "PROVIDER_BAD_RESPONSE"
LEAGUE_NOT_FOUND_CODE = "LEAGUE_NOT_FOUND"
RETRY_MAX_ATTEMPTS = 2
RETRY_BASE_DELAY = 0.5
DEFAULT_AUTH_STATUSES = (401, 403)

_LABELS = {"espn": "ESPN", "yahoo": "Yahoo", "nba": "NBA"}
# How long an idle connection to a provider stays open for the next call. httpx's
# default is 5 s, past which the next read pays a new TCP and TLS handshake. One
# process saw enough traffic to keep its ESPN connections warm; each of four
# workers sees a quarter of it, and their ESPN time doubled on Dec 4 while our own
# time fell. A connection the provider closed meanwhile is dropped at checkout.
KEEPALIVE_S = 60.0
_BODY_PREVIEW = 200


READS = metric(
    "provider.read", "A read of ESPN, Yahoo or the NBA that something here waited for", subject="provider", unit="ms",
    alert=[
        often(10, of=50, level="warning", title="ESPN, Yahoo or the NBA often doesn't answer",
              do="PROVIDER_TIMEOUT and PROVIDER_UNAVAILABLE are most likely theirs, and pass. PROVIDER_BAD_RESPONSE: it answers "
                 "something else than it used to, so our reader of it needs a change. The log line provider_call_failed has "
                 "the address and the start of the answer. The NBA's reads give the error's name for a reason."),
        # A read of ESPN takes 0.1 to 0.6 s
        over(2000, count=25, of=50, level="warning", title="ESPN, Yahoo or the NBA is slow",
             do="Every desk waits for it. If their own app is as slow, there is nothing to do. If not, look for "
                "provider_queue_slow (the NBA: blocking_provider_operation_slow) in the api's log: then our own reads wait "
                "for each other."),
    ])


class _NoCookiePersistenceTransport(httpx.AsyncBaseTransport):
    """Keep response cookies out of a process-wide client's cookie jar."""

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._transport.handle_async_request(request)
        if "set-cookie" in response.headers:
            del response.headers["set-cookie"]
        return response

    async def aclose(self) -> None:
        await self._transport.aclose()


_clients: dict[str, httpx.AsyncClient] = {}
_capacity: dict[str, asyncio.Semaphore] = {}
# The ESPN slots guests may hold among them (core/guests.py): one is taken here first, so a crowd of guests
# waits for each other and an account finds the rest of the slots free.
_guest_capacity: dict[str, asyncio.Semaphore] = {}
# Identical GETs in flight at the same time share one request (core/inflight.py).
_reads = InFlight("provider_get")


def _limit_for(provider: str) -> int:
    return {
        "espn": settings.espn_max_in_flight,
        "yahoo": settings.yahoo_max_in_flight,
        "nba": settings.nba_max_in_flight,
    }.get(provider, settings.nba_max_in_flight)


def _limits(provider: str) -> httpx.Limits:
    limit = _limit_for(provider)
    return httpx.Limits(max_connections=limit, max_keepalive_connections=limit, keepalive_expiry=KEEPALIVE_S)


def _make_client(provider: str) -> httpx.AsyncClient:
    transport = _NoCookiePersistenceTransport(httpx.AsyncHTTPTransport(limits=_limits(provider)))
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(settings.http_timeout, connect=5.0, write=10.0, pool=2.0),
        follow_redirects=True,
        # Each call's connect, TLS, send, reply and receive, for the Latency page.
        event_hooks=phase_hooks(),
    )


def start_provider_runtime() -> None:
    if _clients:
        return
    for provider in _LABELS:
        _clients[provider] = _make_client(provider)
        _capacity[provider] = asyncio.Semaphore(_limit_for(provider))
    _guest_capacity["espn"] = asyncio.Semaphore(settings.espn_guest_max_in_flight)
    get_logger("provider").info(
        "provider_runtime_started",
        espn_max_in_flight=settings.espn_max_in_flight,
        espn_guest_max_in_flight=settings.espn_guest_max_in_flight,
        yahoo_max_in_flight=settings.yahoo_max_in_flight,
        nba_max_in_flight=settings.nba_max_in_flight,
        queue_timeout_s=settings.provider_queue_timeout_seconds,
    )


async def stop_provider_runtime() -> None:
    clients = list(_clients.values())
    _clients.clear()
    _capacity.clear()
    _guest_capacity.clear()
    await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)


def _ensure_provider_runtime(provider: str) -> tuple[httpx.AsyncClient, asyncio.Semaphore]:
    if not _clients:
        start_provider_runtime()
    if provider not in _clients:
        _clients[provider] = _make_client(provider)
        _capacity[provider] = asyncio.Semaphore(_limit_for(provider))
    return _clients[provider], _capacity[provider]


def provider_label(provider: str) -> str:
    return _LABELS.get(provider, provider.upper())


def _redacted_url(url: str) -> str:
    """scheme://host/path for a log line: no query string, and no SWID -- ESPN's
    fan API takes the account's SWID as a path segment."""
    parts = urlsplit(url)
    path = "/".join("{SWID}" if _is_swid_segment(seg) else seg for seg in parts.path.split("/"))
    return f"{parts.scheme}://{parts.netloc}{path}"


def _is_swid_segment(segment: str) -> bool:
    lowered = segment.lower()
    return lowered.startswith(("{", "%7b")) and lowered.endswith(("}", "%7d"))


def _rate_limited(provider: str, exc: RateLimitError) -> ProviderError:
    return ProviderError(
        provider,
        f"{provider_label(provider)} is rate limiting requests — retry in a minute",
        data={"retry_after": exc.retry_after},
    )


class SignInRefused(ProviderAuthError):
    """The provider refused the sign-in the request went with. `answer` is the start of what it answered: for a caller
    that tells an expired sign-in from our own app being turned away, and never for a user or a log."""

    def __init__(self, provider: str, message: Optional[str], answer: str):
        super().__init__(provider, message)
        self.answer = answer


class _RefusedRequest(ClientError):
    """A 4xx with the start of its body, so the failure log can show the
    provider's own reason -- Yahoo's `<yahoo:description>` says "not authorized
    for this API" and "token expired" with the same 403."""

    def __init__(self, status_code: int, preview: str):
        super().__init__("Client error", status_code=status_code)
        self.preview = preview


def _classify_response(response: httpx.Response) -> None:
    status = response.status_code
    if status == 429:
        value = response.headers.get("Retry-After")
        try:
            retry_after = int(value) if value else 60
        except ValueError:
            retry_after = 60
        raise RateLimitError("Rate limited", retry_after=retry_after)
    if status >= 500:
        raise ServerError("Server error", status_code=status)
    if status >= 400:
        raise _RefusedRequest(status, (response.text or "")[:_BODY_PREVIEW])


def _cookie_header(cookies: Optional[dict]) -> Optional[str]:
    """Serialize cookies, dropping empty values.

    A blank `espn_s2=; SWID=` carries no credential but still looks like one to
    everything downstream — including the auth-failure message, which would then
    blame stored cookies for a request that never carried any.
    """
    pairs = [(key, value) for key, value in (cookies or {}).items() if value]
    if not pairs:
        return None
    return "; ".join(f"{key}={value}" for key, value in pairs)


async def _attempt(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    timeout: Optional[float],
    **kwargs: Any,
) -> httpx.Response:
    try:
        request_kwargs = dict(kwargs)
        if timeout is not None:
            # Preserve the configured connect/write/pool ceilings even when a
            # caller supplies a shorter read timeout.
            request_kwargs["timeout"] = httpx.Timeout(
                timeout,
                connect=min(5.0, timeout),
                write=min(10.0, timeout),
                pool=min(2.0, timeout),
            )
        response = await client.request(method, url, **request_kwargs)
        _classify_response(response)
        return response
    except httpx.TimeoutException as exc:
        raise NetworkError("Request timed out") from exc
    except httpx.RequestError as exc:
        raise NetworkError("Request failed") from exc


async def _take_slot(provider: str, capacity: asyncio.Semaphore) -> Callable[[], None]:
    """Wait for a slot at the provider. Answers with what gives it back."""
    guest = _guest_capacity.get(provider) if guests.asking() else None
    if guest is None:
        await capacity.acquire()
        return capacity.release
    await guest.acquire()
    try:
        await capacity.acquire()
    except BaseException:       # gave up waiting: the guests' slot goes to the next of them
        guest.release()
        raise

    def give_back() -> None:
        capacity.release()
        guest.release()

    return give_back


async def _send(
    method: str,
    provider: str,
    url: str,
    *,
    timeout: Optional[float],
    before_retry: Optional[Callable[[], None]] = None,
    **kwargs: Any,
) -> httpx.Response:
    client, capacity = _ensure_provider_runtime(provider)
    queued_at = time.perf_counter()
    try:
        with waiting(f"{provider} slot"):
            give_back = await asyncio.wait_for(_take_slot(provider, capacity), settings.provider_queue_timeout_seconds)
    except asyncio.TimeoutError as exc:
        get_logger("provider").warning(
            "provider_capacity_timeout",
            provider=provider,
            queue_timeout_s=settings.provider_queue_timeout_seconds,
            max_in_flight=_limit_for(provider),
            guest=guests.asking(),
        )
        raise NetworkError("Provider capacity timeout") from exc

    queue_ms = round((time.perf_counter() - queued_at) * 1000)
    started = time.perf_counter()
    with sentry_sdk.start_span(op="http.client", name=f"{method} {provider}") as span:
        span.set_data("provider", provider)
        span.set_data("queue_ms", queue_ms)
        try:
            attempts = RETRY_MAX_ATTEMPTS if method == "GET" else 1
            for attempt in range(1, attempts + 1):
                try:
                    return await _attempt(client, method, url, timeout=timeout, **kwargs)
                except RateLimitError as exc:
                    raise _rate_limited(provider, exc) from exc
                except (NetworkError, ServerError):
                    if attempt >= attempts:
                        raise
                    get_logger("retry").warning(
                        "retry_attempt", function="provider_get", provider=provider, attempt=attempt
                    )
                    if before_retry is not None:
                        before_retry()
                    await asyncio.sleep(RETRY_BASE_DELAY)  # noqa: TID251 before one more try of a read
            raise AssertionError("unreachable")
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000)
            span.set_data("execution_ms", elapsed_ms)
            give_back()
            if queue_ms >= 50:
                get_logger("provider").warning(
                    "provider_queue_slow", provider=provider, queue_ms=queue_ms
                )


def _read_key(provider: str, url: str, *, params: Optional[dict], headers: dict,
              timeout: Optional[float]) -> tuple:
    """What makes two GETs the same read.

    The query is keyed as httpx will send it, in key order: a dict's insertion
    order changes nothing upstream, but the order of a repeated key's values
    (ESPN's `view`) is kept. Every header is in the key, and with them the
    caller's identity -- ESPN's cookies, Yahoo's bearer token -- so two users,
    or one league read with two sets of cookies, never share a response. The
    headers are hashed so the in-flight map never holds a credential. The write
    epoch fences reads across a roster write (core/inflight.py). A guest's reads
    are apart: they wait for the guests' slots, and an account that joined one
    would wait there too.
    """
    query = tuple(sorted(httpx.QueryParams(params or {}).multi_items(), key=lambda item: item[0]))
    header_items = sorted((name.lower(), str(value)) for name, value in headers.items())
    identity = hashlib.sha256(repr(header_items).encode()).hexdigest()
    return (write_epoch(), provider, url, query, identity, timeout, guests.asking())


def _parse_body(response: httpx.Response) -> Any:
    """The body as JSON: orjson first (2-3x faster on ESPN's bodies, and the parse runs
    on the one event loop), the stdlib when orjson refuses one it would read.

    The fallback keeps every body `response.json()` read before readable: orjson turns
    down NaN, Infinity, numbers past a float's range, lone surrogates, a UTF-8 BOM and
    non-UTF-8 text. What neither reads raises ValueError, as `response.json()` did.

    One difference stays: an integer past 64 bits comes back as a float (json keeps it
    an int). No provider sends one; ESPN's largest numbers are millisecond times.
    """
    try:
        return orjson.loads(response.content)
    except orjson.JSONDecodeError:
        return response.json()


async def _dispatch(
    method: str,
    provider: str,
    url: str,
    *,
    timeout: Optional[float],
    **kwargs: Any,
) -> httpx.Response:
    """`_send`, except that a GET joins an identical GET already in flight.

    What is shared is the httpx.Response, never a parsed body: each caller runs
    its own `_parse_body` in `_call`, so callers that build objects from the
    payload or keep it (the league sync reuses the validation payload) never
    hold the same dict. A failure reaches every waiter as the same exception,
    and each maps it to its own error (`not_found`, `expect_key`).

    A joiner shares the request's budgets, not just its answer:

    - Retries: the read is sealed before its retry backoff, so only the callers
      that joined before the first attempt failed share the second; one that
      arrives after the failure sends its own request with its own two attempts,
      exactly as it did before coalescing.
    - Queue: a joiner gives up with the request when the request's own wait for
      a provider slot runs out (PROVIDER_QUEUE_TIMEOUT_SECONDS, 5 s), so one
      that joined t seconds into that wait gets `provider_capacity_timeout` t
      seconds sooner than its own wait would have. Accepted: in the bursts this
      exists for (one page load's routes fired together) joins come within
      milliseconds of the start, and a read that has waited seconds for a slot
      means the cap has been full all that time -- a request of its own would
      have queued behind it, in the backlog that coalescing drains.
    """
    if method != "GET" or not settings.provider_read_coalescing:
        return await _send(method, provider, url, timeout=timeout, **kwargs)
    key = _read_key(provider, url, params=kwargs.get("params"), headers=kwargs.get("headers") or {},
                    timeout=timeout)
    return await _reads.run(
        key,
        lambda seal: _send(method, provider, url, timeout=timeout, before_retry=seal, **kwargs),
        log_fields={"provider": provider, "url": _redacted_url(url)},
        # A joiner's wire is the first caller's: its call is marked as shared.
        on_join=mark_shared,
    )


async def _call(
    method: str,
    provider: str,
    url: str,
    *,
    expect_key: Optional[str],
    timeout: Optional[float],
    auth_statuses: tuple[int, ...],
    league_404: bool,
    not_found: Optional[AppError] = None,
    **request_kwargs: Any,
) -> dict:
    log = get_logger("provider")
    label = provider_label(provider)
    started = time.perf_counter()
    status: Optional[int] = None
    error: Optional[AppError] = None
    body: Any = None
    preview: Optional[str] = None

    try:
        # Each caller's own span, a coalesced GET's joiners included: the time
        # is spent waiting on the provider whoever sent the request.
        with timed(provider, f"{method} {provider}", **{"server.address": urlsplit(url).hostname or ""}):
            response = await _dispatch(method, provider, url, timeout=timeout, **request_kwargs)
    except ProviderError as exc:
        status, error = 429, exc
    except ClientError as exc:
        status = exc.status_code
        preview = getattr(exc, "preview", None) or None
        if status in auth_statuses:
            messages = (
                PROVIDER_AUTH_MESSAGES
                if _sent_credentials(request_kwargs)
                else PROVIDER_AUTH_MISSING_MESSAGES
            )
            error = SignInRefused(provider, messages.get(provider), preview or "")
        elif status == 404 and not_found is not None:
            error = not_found
        elif status == 404 and league_404:
            error = BadRequestError(
                LEAGUE_NOT_FOUND_CODE,
                f"{label} league not found — check the league id and season",
            )
        else:
            error = ProviderError(provider, f"{label} rejected the request ({status}) — retry in a minute")
    except ServerError as exc:
        status = exc.status_code
        error = ProviderError(provider, f"{label} isn't responding — retry in a minute")
    except NetworkError:
        error = ProviderTimeout(provider, f"{label} timed out — retry in a minute")
    else:
        status = response.status_code
        try:
            body = _parse_body(response)
        except ValueError:
            preview = (response.text or "")[:_BODY_PREVIEW]
            error = ProviderError(
                provider,
                f"{label} returned an unreadable response — retry in a minute",
                error_code=BAD_RESPONSE_CODE,
            )
        else:
            if expect_key is not None and not (isinstance(body, dict) and expect_key in body):
                preview = (response.text or "")[:_BODY_PREVIEW]
                error = ProviderError(
                    provider,
                    f"{label} returned an unexpected response — retry in a minute",
                    error_code=BAD_RESPONSE_CODE,
                )

    if error is None:
        return body

    log.warning(
        "provider_call_failed",
        provider=provider,
        method=method,
        status=status,
        elapsed_ms=round((time.perf_counter() - started) * 1000),
        error_code=error.error_code,
        url=_redacted_url(url),
        # An ESPN body can carry a SWID (the fan API's `id`, a league's `owners`)
        body_preview=scrub_string(preview) if preview else preview,
    )
    raise error



def _sent_credentials(request_kwargs: dict) -> bool:
    """Whether the refused request actually carried credentials.

    Both arrive as headers by this point: ESPN's cookies via `_cookie_header`,
    Yahoo's bearer token via Authorization. Only consulted
    after a provider has already answered 401/403, so a public ESPN league —
    which needs no credentials and answers 200 — never reaches it.
    """
    headers = request_kwargs.get("headers") or {}
    return any(
        key.lower() in ("cookie", "authorization") and value
        for key, value in headers.items()
    )


async def provider_get(
    provider: str,
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    cookies: Optional[dict] = None,
    expect_key: Optional[str] = None,
    timeout: Optional[float] = None,
    not_found: Optional[AppError] = None,
) -> dict:
    # A 404 reads as "league not found", which is what it means on the league
    # endpoint; other endpoints pass the error their 404 means as `not_found`.
    request_headers = dict(headers or {})
    cookie = _cookie_header(cookies)
    if cookie:
        request_headers["Cookie"] = cookie
    # An ended sign-in, or a league or an account that isn't there, is a normal no
    with READS.timed(refused=(ProviderAuthError, BadRequestError), provider=provider) as read:
        try:
            return await _call(
                "GET", provider, url,
                expect_key=expect_key, timeout=timeout,
                auth_statuses=DEFAULT_AUTH_STATUSES, league_404=True, not_found=not_found,
                params=params, headers=request_headers,
            )
        except ProviderError as exc:
            read.failed(exc.error_code)
            raise


async def provider_post(
    provider: str,
    url: str,
    *,
    data: Optional[dict] = None,
    headers: Optional[dict] = None,
    expect_key: Optional[str] = None,
    timeout: Optional[float] = None,
    auth_statuses: tuple[int, ...] = DEFAULT_AUTH_STATUSES,
) -> dict:
    # Today's only POST is Yahoo's token exchange, which changes no league data;
    # it is fenced like a roster write anyway, because a POST is the shape the
    # next provider write would take and the fence costs nothing but one missed
    # coalesce.
    async with provider_write():
        return await _call(
            "POST", provider, url,
            expect_key=expect_key, timeout=timeout,
            auth_statuses=auth_statuses, league_404=False,
            data=data, headers=dict(headers or {}),
        )
