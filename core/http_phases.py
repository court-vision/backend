"""
Where an outside HTTP call's time goes on the wire.

httpcore reports each step of a request through the `trace` request extension.
`phase_hooks()` gives an httpx client a request hook that turns those steps
into child spans of the call's `timed()` span (core/tracing.py), each naming
its phase in `cv.phase`; core/request_timing.py adds them up per bucket into
the request's `network` map:

- connect: the DNS lookup and TCP handshake of a new connection
- tls: the TLS handshake of a new connection
- send: the request's headers and body going out
- reply: from the request sent to the first byte of the reply, which is one
  round trip plus the other side's own time
- receive: the rest of the reply arriving (for a streamed reply, such as
  Claude's, as it is written)
- shared: a GET that joined an identical one already in flight
  (services/leagues/providers/http.py) waits on that one's wire (`mark_shared`)

A call on a kept-alive connection has no connect or tls. Time inside a call in
none of these (a free connection from the pool, the client's own Python, a
retry's pause) has no phase. Nothing is made outside a recorded span, so a
call outside any request costs one check.

Works for httpx and for httpx2 (the Anthropic SDK's), which share httpcore's
trace events. Clerk's `requests` session and the NBA's stats SDK have no such
hook: their calls keep their bucket, with no phases.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from core.request_timing import PHASE_ATTR, SHARED
from core.tracing import tracer

# httpcore's trace step (`<logger>.<step>`) -> the phase it is.
PHASES: dict[str, str] = {
    "connection.connect_tcp": "connect",
    "connection.connect_unix_socket": "connect",
    "connection.start_tls": "tls",
    "proxy.start_tls": "tls",  # through an HTTPS proxy (none in production; a dev machine's)
    "http11.send_request_headers": "send",
    "http11.send_request_body": "send",
    "http11.receive_response_headers": "reply",
    "http11.receive_response_body": "receive",
    "http2.send_request_headers": "send",
    "http2.send_request_body": "send",
    "http2.receive_response_headers": "reply",
    "http2.receive_response_body": "receive",
}


class _Phases:
    """One request's open phase spans, fed by httpcore's trace events in order."""

    __slots__ = ("_open",)

    def __init__(self) -> None:
        self._open: dict[str, Any] = {}

    def event(self, name: str) -> None:
        step, _, stage = name.rpartition(".")
        phase = PHASES.get(step)
        if phase is None:
            return
        if stage == "started":
            # A child of the current span: the call's, on the task or thread sending it.
            self._open[step] = tracer.start_span(
                phase, kind=SpanKind.INTERNAL, attributes={PHASE_ATTR: phase}, record_exception=False,
            )
            return
        span = self._open.pop(step, None)
        if span is None:
            return
        if stage == "failed":
            span.set_status(Status(StatusCode.ERROR))
        span.end()


def _recording() -> bool:
    return trace.get_current_span().is_recording()


def _callers(request: Any) -> Optional[Callable[..., Any]]:
    """The trace callback the caller put on the request, if any. A redirect runs the hooks again on a
    request carrying the first hop's extensions, so the callback found there may be this module's own:
    take the one it wraps, or every event of the next hop would be timed twice."""
    found = request.extensions.get("trace")
    return getattr(found, "_cv_wraps", found)


def phase_hooks() -> dict[str, list[Callable[..., Any]]]:
    """`event_hooks` for an `httpx.AsyncClient` (or httpx2's) whose calls' phases are timed."""

    async def on_request(request: Any) -> None:
        if not _recording():
            return
        phases = _Phases()
        previous = _callers(request)

        async def on_event(name: str, info: dict) -> None:
            phases.event(name)
            if previous is not None:
                await previous(name, info)

        on_event._cv_wraps = previous  # type: ignore[attr-defined]
        request.extensions["trace"] = on_event

    return {"request": [on_request]}


def sync_phase_hooks() -> dict[str, list[Callable[..., Any]]]:
    """`event_hooks` for a blocking `httpx.Client`, run off the loop with the request's context."""

    def on_request(request: Any) -> None:
        if not _recording():
            return
        phases = _Phases()
        previous = _callers(request)

        def on_event(name: str, info: dict) -> None:
            phases.event(name)
            if previous is not None:
                previous(name, info)

        on_event._cv_wraps = previous  # type: ignore[attr-defined]
        request.extensions["trace"] = on_event

    return {"request": [on_request]}


def mark_shared() -> None:
    """The current call joined an identical read in flight: its time is that read's wire."""
    trace.get_current_span().set_attribute(PHASE_ATTR, SHARED)
