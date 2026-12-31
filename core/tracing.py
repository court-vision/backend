"""
OpenTelemetry for the api: one server span per request, a child span wherever
the request waits on something, and where those spans go.

`init_tracing(sink)` (main.py, at import) installs the tracer provider with
two destinations:

- always, `RequestRollup` (core/request_timing.py), which collects each
  request's spans and passes the finished request to `sink`: a point of the
  metric `api.request` (services/measures/request_metrics.py), which the data-platform
  dashboard's Latency page reads;
- when Railway tracing is on for the service (Railway then sets
  OTEL_EXPORTER_OTLP_ENDPOINT on the next deploy), a batch exporter to
  Railway's collector, for each traced request's waterfall on its Traces page.

The spans are explicit, at the places a request leaves our own Python:
`timed()` around a provider, Claude, Clerk or internal-service call,
`waiting()` around a queue for a slot, and every Peewee query and Redis
command (wrapped here). There is no library auto-instrumentation: it would add
`traceparent` headers to every request to ESPN, Yahoo and the NBA, which have
no use for them (and the NBA CDN is picky about headers). Calls to our own
services carry one (`trace_headers`), so their spans join the request's trace
once those services are traced too.

Sampling: Railway's edge decides which requests it traces and says so in the
`traceparent` header it forwards. Export follows that decision, but every
request is recorded either way, because the rollup needs all of them. Spans
outside a request (startup, background loops) are not recorded at all.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterable
from typing import Any, Optional

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import Decision, Sampler, SamplingResult
from opentelemetry.trace import SpanKind
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cv_core.correlation_middleware import route_template
from metrics_client.asgi import QUIET
from core.app_map_crawl import APP_MAP_CRAWL_HEADER
from core.middleware import cors_allows
from core.request_timing import (BUCKET_ATTR, CRAWL_ATTR, DESK_ATTR, REQUEST_ATTR, USER_ATTR, WHO_ATTR, RequestRollup,
                                 RequestSink, key_of, route_word)

tracer = trace.get_tracer("court-vision.api")

_rollup: Optional[RequestRollup] = None     # once the provider is installed
_exporting = False

_STATEMENT_MAX = 2000

# A page says which desk it is on in this header, on the calls that need a sign-in (the frontend's src/lib/http.ts).
# Anybody can send one, so only a desk's own word is taken.
DESK_HEADER = "x-desk"
DESKS = frozenset({"home", "week", "draft", "scout", "team", "ai", "developer", "account"})
COMMAND_LINE = "cv"     # where a call with cv's own token comes from


def timed(bucket: str, name: str, *, call: bool = True, **attributes: Any):
    """A span for one call outside our own Python, counted in `bucket`.

    `with timed("espn", "GET espn"):` around the await. `call=False` is time
    in the bucket that is not a call of its own (a DB operation, whose queries
    are the calls). Exceptions mark the span as failed but are not recorded on
    it: their text can quote a provider's response.
    """
    return tracer.start_as_current_span(
        name,
        kind=SpanKind.CLIENT if call else SpanKind.INTERNAL,
        attributes={BUCKET_ATTR: bucket, **attributes},
        record_exception=False,
    )


def waiting(name: str):
    """A span for time spent queued for a slot (DB, CPU, provider, service)."""
    return tracer.start_as_current_span(
        name,
        kind=SpanKind.INTERNAL,
        attributes={BUCKET_ATTR: "wait"},
        record_exception=False,
    )


def trace_headers(headers: Optional[dict] = None) -> dict:
    """`headers` plus the current trace's `traceparent`, for calls to our own services."""
    carrier = dict(headers or {})
    propagate.inject(carrier)
    return carrier


def exporting() -> bool:
    """Whether spans go to Railway, i.e. whether a stored trace id can be opened there."""
    return _exporting


class _RequestSampler(Sampler):
    """Record every request; export the ones Railway's edge traces.

    No parent: a server span is a request that came without a `traceparent`
    (Railway tracing off, or a caller inside the private network), sampled;
    any other span outside a request is dropped. A remote parent is the
    edge's decision, followed for export but always recorded. Below that,
    children follow their parent.
    """

    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None,
                      links=None, trace_state=None) -> SamplingResult:
        parent = trace.get_current_span(parent_context)
        context = parent.get_span_context()
        if not context.is_valid:
            if kind is SpanKind.SERVER:
                return SamplingResult(Decision.RECORD_AND_SAMPLE, attributes)
            return SamplingResult(Decision.DROP)
        if not context.is_remote and not parent.is_recording():
            return SamplingResult(Decision.DROP, trace_state=context.trace_state)
        decision = Decision.RECORD_AND_SAMPLE if context.trace_flags.sampled else Decision.RECORD_ONLY
        return SamplingResult(decision, attributes, context.trace_state)

    def get_description(self) -> str:
        return "CourtVisionRequestSampler"


def init_tracing(sink: RequestSink, *, service_name: str, version: str, database: Any = None) -> bool:
    """Install the tracer provider (once per process). Returns True when it did."""
    global _rollup, _exporting
    if _rollup is not None:
        return False

    attributes = {"service.version": os.environ.get("OTEL_SERVICE_VERSION") or version}
    if not os.environ.get("OTEL_SERVICE_NAME"):
        attributes["service.name"] = service_name
    provider = TracerProvider(resource=Resource.create(attributes), sampler=_RequestSampler())
    rollup = RequestRollup(sink)
    provider.add_span_processor(rollup)

    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        _exporting = True

    trace.set_tracer_provider(provider)
    if database is not None:
        trace_queries(database)
    _trace_redis()
    _rollup = rollup
    return True


def trace_queries(database: Any) -> None:
    """One span per Peewee query (every query goes through `execute_sql`).

    `init_tracing` wraps the main pool; a second pool (the AI stats reader's)
    wraps itself when it is built.
    """
    execute_sql = database.execute_sql

    def traced_execute_sql(sql, *args, **kwargs):
        statement = sql if isinstance(sql, str) else str(sql)
        with tracer.start_as_current_span(
            (statement.split(None, 1) or ["query"])[0].upper(),
            kind=SpanKind.CLIENT,
            attributes={
                BUCKET_ATTR: "postgres",
                "db.system.name": "postgresql",
                # The parameterised text only: values travel separately and are never recorded.
                "db.query.text": statement[:_STATEMENT_MAX],
            },
            record_exception=False,
        ):
            return execute_sql(sql, *args, **kwargs)

    database.execute_sql = traced_execute_sql


def _trace_redis() -> None:
    """One span per Redis command. Redis holds the rate-limit counters, read on
    every rate-limited request (core/rate_limit.py)."""
    try:
        import redis
    except ImportError:  # pragma: no cover - redis is a pinned dependency
        return
    execute_command = redis.Redis.execute_command

    def traced_execute_command(self, *args, **options):
        command = str(args[0]).upper() if args else "COMMAND"
        with tracer.start_as_current_span(
            command,
            kind=SpanKind.CLIENT,
            attributes={BUCKET_ATTR: "redis", "db.system.name": "redis"},
            record_exception=False,
        ):
            return execute_command(self, *args, **options)

    redis.Redis.execute_command = traced_execute_command


def is_event_stream(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    return any(name.lower() == b"content-type" and value.lower().startswith(b"text/event-stream") for name, value in headers)


def timing_headers(headers: list, key: str, route: Optional[str], app_ms: float, origin: Optional[str]) -> list:
    """`headers` plus `Server-Timing` with the request's key, its route and our own time so far, and
    `Timing-Allow-Origin` for an origin CORS allows, so its page can read both (the
    browser's half of the request, services/measures/browser_timings.py). A stream's answer gets
    neither: its time to the first byte is not its time."""
    if is_event_stream(headers):
        return headers
    said = [f'cv;desc="{key}"', *([f'route;desc="{route_word(key, route)}"'] if route else []), f"app;dur={app_ms:.1f}"]
    out = [*headers, (b"server-timing", ", ".join(said).encode("latin-1"))]
    if origin and cors_allows(origin):
        out.append((b"timing-allow-origin", origin.encode("latin-1")))
    return out


def person(scope: Scope, headers: dict[str, str]) -> dict[str, Any]:
    """Who asked and from which desk, as span attributes; nothing when no dependency found out who it is
    (api/deps.get_db_user)."""
    state = scope.get("state") or {}
    user = state.get("user_id")
    if user is None:
        return {}
    said = {USER_ATTR: user, WHO_ATTR: "guest" if state.get("guest") else "user"}
    desk = COMMAND_LINE if state.get("cv_token_id") is not None else headers.get(DESK_HEADER)
    if desk == COMMAND_LINE or desk in DESKS:
        said[DESK_ATTR] = desk
    return said


class RequestSpanMiddleware:
    """Opens each request's server span; the outermost of the app's middlewares.

    Continues the trace Railway's edge started when the request carries a
    `traceparent`. The route template (`/v1/players/{player_id}/stats`) and the
    status are set when the response is done, and so is who asked (`person`).
    What gofer asks to know how we are (`QUIET`) and CORS preflights get no span. Each answer says its key, its route and our time
    to its first byte in `Server-Timing` (`timing_headers`). A request from the app
    map's crawl is traced but not timed: its span says so (`CRAWL_ATTR`), which
    leaves it out of what is measured, and its answer has no key for a
    browser's half to come back with.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or scope.get("method") == "OPTIONS"
                or scope.get("path") in QUIET):
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in scope.get("headers") or []
        }
        method = scope.get("method") or "GET"
        status: Optional[int] = None
        started = 0.0  # set as the span opens
        key = ""
        over = streams = False
        crawl = APP_MAP_CRAWL_HEADER in headers

        async def send_noting_status(message: Message) -> None:
            nonlocal status, over, streams
            if message["type"] == "http.response.start":
                status = message["status"]
                streams = is_event_stream(message.get("headers") or [])
                if key:
                    app_ms = (time.perf_counter() - started) * 1000
                    route = route_template(Request(scope))
                    message = {**message, "headers": timing_headers(
                        list(message.get("headers") or []), key, route and f"{method} {route}", app_ms, headers.get("origin"))}
            await send(message)
            over = message["type"] == "http.response.body" and not message.get("more_body")

        with tracer.start_as_current_span(
            method,
            context=propagate.extract(headers),
            kind=SpanKind.SERVER,
            attributes={REQUEST_ATTR: True, "http.request.method": method, "url.path": scope.get("path") or ""},
            record_exception=False,
        ) as span:
            # The header's clock starts with the span's: a pause while the span opens would
            # otherwise count in the header and not in the request's row, and our time to the
            # first byte could read longer than the whole request.
            started = time.perf_counter()
            if crawl:
                span.set_attribute(CRAWL_ATTR, True)
            elif span.is_recording():
                key = key_of(span.get_span_context().span_id)
            try:
                await self.app(scope, receive, send_noting_status)
            except asyncio.CancelledError:
                status = status or 499  # the client went away
                raise
            except Exception:
                # Also when it broke halfway through an answer that began well. A stream always broke there: the
                # middlewares between here and the route end its answer properly, and only then raise.
                if not over or streams:
                    status = 500
                raise
            finally:
                route = route_template(Request(scope))
                if route:
                    span.set_attribute("http.route", route)
                    span.update_name(f"{method} {route}")
                span.set_attribute("http.response.status_code", status or 500)
                span.set_attributes(person(scope, headers))
