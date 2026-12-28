"""
Where each request's time went.

Every API request runs inside one OpenTelemetry server span (core/tracing.py),
and each place it waits on something other than our own Python carries a child
span naming its bucket in `cv.bucket`: an ESPN, Yahoo or NBA call
(services/providers), the Claude API (services/ai), one of our internal
services (features, sqlmate, fantasy-writer), a Postgres query, a Redis
command, Clerk, or a queue for a free DB, CPU or provider slot ("wait").

`RequestRollup` holds each request's spans until its server span ends, then
hands the request to a sink (`RequestQueue`, drained by
services/request_timings.py). `summarize` turns one request into its
ops.request_timings row: the total, the total split into buckets, and each
outside HTTP call's share split again into phases on the wire
(core/http_phases.py).

Splitting the total: calls overlap (one route reads the lineup and the free
agents at once), so each moment of the request is shared equally among the
buckets busy at that moment, and a moment with nothing outstanding is our own
code ("app"). The parts therefore always add up to the total. When spans nest
(the wait for a provider slot inside that provider's call), the innermost busy
span decides the bucket.

Splitting a bucket into phases (`network`, keyed "espn.reply"): a call's phase
spans are its innermost spans, so each moment a bucket is given is shared
again equally among the phases its innermost spans are in. A moment in a call
but in no phase (the pool, the client's own Python, a retry's pause) is the
bucket's "other", so a bucket with any phase has phases that add up to its
part. A bucket with none (Postgres, Redis, a call no hook times) is not in
`network`. `new_connections` counts each bucket's connect phases.

Time on our own wire (`wire`, keyed by bucket): the part of each of our own
pieces' share (Postgres, Redis, features, sqlmate, fantasy-writer) that the
data spent in transit rather than being worked on. Each span of such a call
gets the fraction of its time that was wire, and each moment a bucket is given
is counted as wire by the mean fraction of its innermost spans:
- a connect, TLS, send or receive phase is all wire;
- a reply phase, and a call with no phases, is wire for its time beyond the
  service's own (`cv.service_ms`, which the service reports), and not at all
  when the service reports none;
- a Postgres query or Redis command is wire for one round trip
  (`set_round_trip`, measured by services/round_trips.py), at most all of it.
  An estimate: neither server says when its packets arrived, and a large
  result's transfer beyond the first round trip is not counted.
`wire` is a share of `parts`, never added to it. `request_key` (`key_of`) is what
the api sends the browser in `Server-Timing`, and what the browser's own timing of
the call comes back with (ops.browser_timings).
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Callable, Mapping, Optional, Sequence

from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor
from opentelemetry.trace import SpanKind, StatusCode

# Span attribute naming a span's bucket.
BUCKET_ATTR = "cv.bucket"
# Set on the server span core/tracing.py opens for each request.
REQUEST_ATTR = "cv.request"
# Set beside it on a request the app map's crawl sent (core/app_map_crawl.py).
CRAWL_ATTR = "cv.crawl"
# Set beside it once a dependency knows who asked (services/request_metrics.py): their user's id, what they are
# (`user`, `guest`), and the desk they were on, by the page's own word (core/tracing.DESKS).
USER_ATTR = "cv.user"
WHO_ATTR = "cv.who"
DESK_ATTR = "cv.desk"
# A span's phase of an outside HTTP call (core/http_phases.py lists them).
PHASE_ATTR = "cv.phase"
# The phase of a GET that joined an identical one already in flight.
SHARED = "shared"

# Made as the app loads, so before the workers are forked (serve.py): each knows the keys the others gave out. A new
# process doesn't know the last one's, which loses the browser's half of the few requests around a deploy.
_MARK = os.urandom(16)


def key_of(span_id: int) -> str:
    """The key the browser knows a request by: the start of its server span's id, and a mark that only we can make."""
    start = f"{span_id:016x}"[:12]
    return start + hashlib.blake2b(start.encode(), key=_MARK, digest_size=2).hexdigest()


def gave_out(key: str) -> bool:
    """Whether a key that came back is one of ours. Anyone can post one."""
    return key == key_of(int(key, 16))
CONNECT = "connect"
# A bucket's time in none of its phases.
OTHER = "other"
# The phase from a request sent to its reply's first byte: the far end's work and the trip.
REPLY = "reply"
# Set on a call to one of our own services: the service's own time on it (ms), as it reported it.
SERVICE_MS_ATTR = "cv.service_ms"

APP = "app"
WAIT = "wait"
OTHER_HTTP = "other_http"
# Buckets that are never an outside call, so their time has no phases.
_NO_PHASES = frozenset({APP, WAIT})
# Our own pieces: the time their calls spend in transit is time on our own wire.
OURS = frozenset({"postgres", "redis", "features", "sqlmate", "fantasy_writer"})
# Phases that are nothing but bytes in transit.
_WIRE_PHASES = frozenset({CONNECT, "tls", "send", "receive"})
# Buckets whose calls are one round trip each, so their wire is estimated from a ping.
ROUND_TRIP_BUCKETS = ("postgres", "redis")

# This process's latest round trip to each of ROUND_TRIP_BUCKETS, in ms.
_round_trips: dict[str, float] = {}


def set_round_trip(bucket: str, ms: Optional[float]) -> None:
    """Record this process's round trip to `bucket` (None forgets it: no estimate)."""
    if ms is None:
        _round_trips.pop(bucket, None)
    else:
        _round_trips[bucket] = ms


# A request with more spans than this (thousands of queries) keeps its first
# ones; the rest of its time reads as our own code.
MAX_SPANS_PER_REQUEST = 2000

RequestSink = Callable[[ReadableSpan, list[ReadableSpan]], None]


class RequestRollup(SpanProcessor):
    """Collects each request's spans in this process until the request ends.

    A span belongs to the request whose server span it descends from; spans
    outside any request (startup, background loops) are never tracked. Runs on
    whatever thread starts or ends a span (DB queries end on the DB workers),
    hence the lock; the work under it is a few dict operations.
    """

    def __init__(self, sink: RequestSink) -> None:
        self._sink = sink
        self._lock = threading.Lock()
        self._request_of: dict[int, int] = {}  # span id -> its request's server span id
        self._open: dict[int, list[ReadableSpan]] = {}  # server span id -> its ended spans

    def on_start(self, span: Span, parent_context=None) -> None:
        span_id = span.get_span_context().span_id
        if span.kind is SpanKind.SERVER and span.attributes.get(REQUEST_ATTR):
            with self._lock:
                self._open[span_id] = []
                self._request_of[span_id] = span_id
            return
        parent = span.parent
        if parent is None:
            return
        with self._lock:
            request = self._request_of.get(parent.span_id)
            if request is not None and request in self._open:
                self._request_of[span_id] = request

    def on_end(self, span: ReadableSpan) -> None:
        span_id = span.get_span_context().span_id
        with self._lock:
            request = self._request_of.pop(span_id, None)
            if request is None:
                return
            if request != span_id:
                spans = self._open.get(request)
                # None: the request already ended (a task it started outlived it).
                if spans is not None and len(spans) < MAX_SPANS_PER_REQUEST:
                    spans.append(span)
                return
            spans = self._open.pop(span_id, [])
        self._sink(span, spans)

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class RequestQueue:
    """Finished requests waiting to be written, oldest first.

    Bounded: when the writer falls behind, new requests are dropped and
    counted, so a database outage costs dashboard rows, never memory.
    """

    def __init__(self, maxlen: int) -> None:
        self._items: deque[tuple[ReadableSpan, list[ReadableSpan]]] = deque()
        self._maxlen = maxlen
        self._lock = threading.Lock()
        self.dropped = 0

    def __call__(self, server: ReadableSpan, spans: list[ReadableSpan]) -> None:
        with self._lock:
            if len(self._items) >= self._maxlen:
                self.dropped += 1
                return
            self._items.append((server, spans))

    def __len__(self) -> int:
        return len(self._items)

    def take(self, limit: int) -> list[tuple[ReadableSpan, list[ReadableSpan]]]:
        with self._lock:
            count = min(limit, len(self._items))
            return [self._items.popleft() for _ in range(count)]

    def take_dropped(self) -> int:
        with self._lock:
            dropped, self.dropped = self.dropped, 0
            return dropped


def summarize(
    server: ReadableSpan,
    spans: Sequence[ReadableSpan],
    *,
    service: str,
    version: Optional[str],
    keep_trace_id: bool,
    trips: Optional[Mapping[str, float]] = None,
) -> Optional[dict]:
    """The ops.request_timings row for one request, or None for a request no
    route matched (scanners' 404s would only bury the real routes) and for one
    the app map's crawl sent (it opens the desks in bursts nobody waits for,
    which would stand in the numbers for how long people wait). `trips` is the
    round trip per bucket (ms) to estimate wire with; this process's latest by
    default."""
    attributes = server.attributes or {}
    route = attributes.get("http.route")
    if not route or attributes.get(CRAWL_ATTR) or server.start_time is None or server.end_time is None:
        return None
    start, end = server.start_time, max(server.end_time, server.start_time)

    spans = [s for s in spans if s.start_time is not None and s.end_time is not None]
    index = {s.get_span_context().span_id: i for i, s in enumerate(spans)}
    parent_of = [
        index.get(s.parent.span_id) if s.parent is not None else None
        for s in spans
    ]
    ancestors = [_ancestors(i, parent_of) for i in range(len(spans))]
    buckets = [_bucket(i, spans, parent_of) for i in range(len(spans))]
    phases = [(s.attributes or {}).get(PHASE_ATTR) for s in spans]
    wire_of = _wire_fractions(spans, parent_of, ancestors, buckets, phases,
                              _round_trips if trips is None else trips)

    parts, network, wire = _split(start, end, spans, ancestors, buckets, phases, wire_of)
    _add_other(parts, network)
    new_connections: dict[str, int] = {}
    calls: dict[str, int] = {}
    for i, span in enumerate(spans):
        # A connect that failed opened nothing; its time stays in `network`.
        if phases[i] == CONNECT and buckets[i] not in _NO_PHASES and span.status.status_code is not StatusCode.ERROR:
            new_connections[buckets[i]] = new_connections.get(buckets[i], 0) + 1
        # A call is the outermost client span of its bucket: a provider call's
        # retries, or the HTTP request inside a traced client call, are one call.
        if span.kind is not SpanKind.CLIENT:
            continue
        if any(spans[j].kind is SpanKind.CLIENT and buckets[j] == buckets[i] for j in ancestors[i]):
            continue
        calls[buckets[i]] = calls.get(buckets[i], 0) + 1

    context = server.get_span_context()
    return {
        "started_at": datetime.fromtimestamp(start / 1e9, tz=timezone.utc),
        "service": service,
        "method": attributes.get("http.request.method") or "GET",
        "route": route,
        "status_code": int(attributes.get("http.response.status_code") or 500),
        "duration_ms": round((end - start) / 1e6, 1),
        "parts": {bucket: round(ns / 1e6, 1) for bucket, ns in parts.items() if ns > 0},
        "calls": calls,
        "network": {key: round(ns / 1e6, 1) for key, ns in network.items() if ns > 0},
        "new_connections": new_connections,
        "wire": {bucket: round(ns / 1e6, 1) for bucket, ns in wire.items() if ns > 0},
        "request_key": key_of(context.span_id),
        "trace_id": f"{context.trace_id:032x}" if keep_trace_id and context.trace_flags.sampled else None,
        "version": version,
    }


def _add_other(parts: dict[str, float], network: dict[str, float]) -> None:
    """Each bucket with a phase gets "other", its part's rest, so its phases add up to its part."""
    phased: dict[str, float] = {}
    for key, ns in network.items():
        bucket = key.split(".", 1)[0]
        phased[bucket] = phased.get(bucket, 0.0) + ns
    for bucket, ns in phased.items():
        rest = parts.get(bucket, 0.0) - ns
        if rest > 1_000:  # a microsecond: below it, the float sums' own noise
            network[f"{bucket}.{OTHER}"] = rest


def _ancestors(i: int, parent_of: list[Optional[int]]) -> frozenset[int]:
    seen: list[int] = []
    j = parent_of[i]
    while j is not None and j not in seen:
        seen.append(j)
        j = parent_of[j]
    return frozenset(seen)


def _bucket(i: int, spans: Sequence[ReadableSpan], parent_of: list[Optional[int]]) -> str:
    """The span's own bucket, else the nearest enclosing span's."""
    j: Optional[int] = i
    steps = 0
    while j is not None and steps <= len(spans):
        bucket = (spans[j].attributes or {}).get(BUCKET_ATTR)
        if bucket:
            return str(bucket)
        j = parent_of[j]
        steps += 1
    return OTHER_HTTP if spans[i].kind is SpanKind.CLIENT else APP


def _wire_fractions(
    spans: Sequence[ReadableSpan],
    parent_of: list[Optional[int]],
    ancestors: list[frozenset[int]],
    buckets: list[str],
    phases: list[Optional[str]],
    trips: Mapping[str, float],
) -> list[float]:
    """Each span's fraction of its own time that was on our own wire (module docstring)."""
    phased = {j for i, phase in enumerate(phases) if phase for j in ancestors[i]}
    fractions: list[float] = []
    for i, span in enumerate(spans):
        bucket, phase = buckets[i], phases[i]
        width = (span.end_time - span.start_time) / 1e6
        if bucket not in OURS or width <= 0:
            fractions.append(0.0)
        elif phase in _WIRE_PHASES:
            fractions.append(1.0)
        elif phase == REPLY:
            fractions.append(_beyond(width, _service_ms(parent_of[i], spans, parent_of)))
        elif phase or span.kind is not SpanKind.CLIENT or i in phased:
            # Another phase (a shared read), our own work in a call, or a call whose
            # moments on the wire are its phases'.
            fractions.append(0.0)
        elif bucket in trips:
            fractions.append(min(1.0, max(0.0, trips[bucket]) / width))
        else:
            fractions.append(_beyond(width, _service_ms(i, spans, parent_of)))
    return fractions


def _service_ms(i: Optional[int], spans: Sequence[ReadableSpan], parent_of: list[Optional[int]]
                ) -> Optional[float]:
    """The service's own time reported on span `i` or the nearest span around it."""
    steps = 0
    while i is not None and steps <= len(spans):
        own = (spans[i].attributes or {}).get(SERVICE_MS_ATTR)
        if isinstance(own, (int, float)) and not isinstance(own, bool):
            return float(own)
        i = parent_of[i]
        steps += 1
    return None


def _beyond(width: float, own: Optional[float]) -> float:
    """The fraction of `width` beyond the service's own time; 0 when it reported none."""
    if own is None:
        return 0.0
    return min(1.0, max(0.0, (width - own) / width))


def _split(
    start: int,
    end: int,
    spans: Sequence[ReadableSpan],
    ancestors: list[frozenset[int]],
    buckets: list[str],
    phases: list[Optional[str]],
    wire_of: Sequence[float],
) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
    """Nanoseconds per bucket over [start, end], per "bucket.phase", and per bucket on
    our own wire; see the module docstring."""
    events: list[tuple[int, int, int]] = []
    for i, span in enumerate(spans):
        lo, hi = max(span.start_time, start), min(span.end_time, end)
        if hi > lo:
            events.append((lo, 1, i))
            events.append((hi, 0, i))
    events.sort()  # at one instant, ends (0) before starts (1)

    parts: dict[str, float] = {}
    network: dict[str, float] = {}
    wire: dict[str, float] = {}
    active: set[int] = set()
    cursor = start
    for at, starts, i in events:
        if at > cursor:
            _share(parts, network, wire, at - cursor, active, ancestors, buckets, phases, wire_of)
            cursor = at
        if starts:
            active.add(i)
        else:
            active.discard(i)
    if end > cursor:
        _share(parts, network, wire, end - cursor, active, ancestors, buckets, phases, wire_of)
    return parts, network, wire


def _share(
    parts: dict[str, float],
    network: dict[str, float],
    wire: dict[str, float],
    width: int,
    active: set[int],
    ancestors: list[frozenset[int]],
    buckets: list[str],
    phases: list[Optional[str]],
    wire_of: Sequence[float],
) -> None:
    innermost: dict[str, list[int]] = {}
    for i in active:
        if not any(i in ancestors[j] for j in active if j != i):
            innermost.setdefault(buckets[i], []).append(i)
    if not innermost:
        parts[APP] = parts.get(APP, 0.0) + width
        return
    each = width / len(innermost)
    for bucket, members in innermost.items():
        parts[bucket] = parts.get(bucket, 0.0) + each
        if bucket in _NO_PHASES:
            continue
        on_wire = sum(wire_of[i] for i in members) / len(members)
        if on_wire > 0:
            wire[bucket] = wire.get(bucket, 0.0) + each * on_wire
        bucket_phases = {phases[i] for i in members}
        # Moments in no phase (None) take their share, which `_add_other` gives back.
        share = each / len(bucket_phases)
        for phase in bucket_phases:
            if phase:
                key = f"{bucket}.{phase}"
                network[key] = network.get(key, 0.0) + share
