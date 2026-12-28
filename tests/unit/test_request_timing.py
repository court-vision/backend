"""
core/request_timing.py: how one request's spans become its ops.request_timings
row, and how the rollup collects a request's spans.

`summarize` is checked on hand-built spans (times in ms from the request's
start) so each split can be worked out on paper; the rollup and the sampler
run on a real tracer provider of their own, never the process-wide one.
"""

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, Status, StatusCode, TraceFlags

from core import request_timing
from core.request_timing import (
    BUCKET_ATTR,
    MAX_SPANS_PER_REQUEST,
    PHASE_ATTR,
    REQUEST_ATTR,
    SERVICE_MS_ATTR,
    RequestQueue,
    RequestRollup,
    gave_out,
    key_of,
    set_round_trip,
    summarize,
)
from core.tracing import _RequestSampler
from db.models.request_timing import RequestTiming

TRACE_ID = 0x0123456789ABCDEF0123456789ABCDEF
T0 = 1_760_000_000_000_000_000  # ns
MS = 1_000_000


def _context(span_id: int, *, sampled: bool = True) -> SpanContext:
    flags = TraceFlags(TraceFlags.SAMPLED if sampled else TraceFlags.DEFAULT)
    return SpanContext(TRACE_ID, span_id, is_remote=False, trace_flags=flags)


def _server(start: float = 0, end: float = 100, *, route="/v1/things/{thing_id}", status=200,
            sampled=True) -> ReadableSpan:
    attributes = {REQUEST_ATTR: True, "http.request.method": "GET", "http.response.status_code": status}
    if route:
        attributes["http.route"] = route
    return ReadableSpan(
        name="GET", context=_context(1, sampled=sampled), kind=SpanKind.SERVER, attributes=attributes,
        start_time=T0 + int(start * MS), end_time=T0 + int(end * MS),
    )


def _span(span_id: int, start: float, end: float, *, bucket=None, parent: int = 1,
          kind=SpanKind.CLIENT, phase=None, failed: bool = False, own_ms=None) -> ReadableSpan:
    attributes = {BUCKET_ATTR: bucket} if bucket else {}
    if phase:
        attributes[PHASE_ATTR] = phase
    if own_ms is not None:
        attributes[SERVICE_MS_ATTR] = own_ms
    return ReadableSpan(
        name=f"span {span_id}", context=_context(span_id), parent=_context(parent), kind=kind,
        attributes=attributes,
        start_time=T0 + int(start * MS), end_time=T0 + int(end * MS),
        status=Status(StatusCode.ERROR) if failed else Status(StatusCode.UNSET),
    )


def _phase(span_id: int, start: float, end: float, phase: str, *, parent: int, failed: bool = False
           ) -> ReadableSpan:
    """A phase of the call `parent`, as core/http_phases.py opens it: no bucket of its own."""
    return _span(span_id, start, end, parent=parent, kind=SpanKind.INTERNAL, phase=phase, failed=failed)


def _row(server, spans, *, keep_trace_id=False, trips=None):
    return summarize(server, spans, service="api", version="abc123", keep_trace_id=keep_trace_id,
                     trips=trips or {})


@pytest.mark.unit
def test_sequential_calls_split_the_request_and_the_rest_is_our_code():
    row = _row(_server(), [_span(2, 10, 60, bucket="espn"), _span(3, 70, 80, bucket="postgres")])

    assert row["parts"] == {"espn": 50.0, "postgres": 10.0, "app": 40.0}
    assert row["calls"] == {"espn": 1, "postgres": 1}
    assert row["duration_ms"] == 100.0
    assert row["route"] == "/v1/things/{thing_id}"
    assert (row["service"], row["method"], row["status_code"], row["version"]) == ("api", "GET", 200, "abc123")
    assert row["started_at"].timestamp() == pytest.approx(T0 / 1e9)


@pytest.mark.unit
def test_overlapping_calls_share_the_time_they_overlap():
    row = _row(_server(), [_span(2, 10, 60, bucket="espn"), _span(3, 30, 80, bucket="yahoo")])

    # 10-30 ESPN alone, 30-60 both (15 each), 60-80 Yahoo alone
    assert row["parts"] == {"espn": 35.0, "yahoo": 35.0, "app": 30.0}
    assert sum(row["parts"].values()) == pytest.approx(row["duration_ms"])


@pytest.mark.unit
def test_the_innermost_span_decides_the_bucket():
    # The wait for a provider slot runs inside that provider's call.
    row = _row(_server(), [
        _span(2, 10, 90, bucket="espn"),
        _span(3, 10, 30, bucket="wait", parent=2, kind=SpanKind.INTERNAL),
    ])

    assert row["parts"] == {"wait": 20.0, "espn": 60.0, "app": 20.0}
    assert row["calls"] == {"espn": 1}


@pytest.mark.unit
def test_a_db_operation_is_postgres_time_and_its_queries_are_the_calls():
    row = _row(_server(), [
        _span(2, 10, 50, bucket="postgres", kind=SpanKind.INTERNAL),
        _span(3, 15, 20, bucket="postgres", parent=2),
        _span(4, 30, 40, bucket="postgres", parent=2),
    ])

    assert row["parts"] == {"postgres": 40.0, "app": 60.0}
    assert row["calls"] == {"postgres": 2}


@pytest.mark.unit
def test_an_unlabelled_span_takes_its_enclosing_bucket_and_is_not_a_second_call():
    row = _row(_server(), [
        _span(2, 10, 50, bucket="features"),
        _span(3, 12, 48, parent=2),  # e.g. the HTTP request inside the features call
        _span(4, 60, 70),            # an unlabelled outbound call of its own
        _span(5, 80, 90, kind=SpanKind.INTERNAL),
    ])

    assert row["parts"] == {"features": 40.0, "other_http": 10.0, "app": 50.0}
    assert row["calls"] == {"features": 1, "other_http": 1}


@pytest.mark.unit
def test_time_outside_the_request_is_clipped():
    row = _row(_server(0, 100), [_span(2, -20, 30, bucket="redis"), _span(3, 90, 150, bucket="espn")])

    assert row["parts"] == {"redis": 30.0, "espn": 10.0, "app": 60.0}
    assert row["duration_ms"] == 100.0


@pytest.mark.unit
def test_an_unmatched_request_has_no_row():
    assert _row(_server(route=None, status=404), []) is None


@pytest.mark.unit
def test_trace_id_is_kept_only_for_a_trace_railway_has():
    assert _row(_server(), [], keep_trace_id=True)["trace_id"] == f"{TRACE_ID:032x}"
    assert _row(_server(sampled=False), [], keep_trace_id=True)["trace_id"] is None
    assert _row(_server(), [], keep_trace_id=False)["trace_id"] is None


@pytest.mark.unit
def test_a_row_has_only_the_table_columns():
    row = _row(_server(), [_span(2, 10, 60, bucket="espn")])

    assert set(row) <= set(RequestTiming._meta.fields) - {"id"}


# ---- a call's phases on the wire ----

@pytest.mark.unit
def test_a_new_connections_phases_split_its_calls_part():
    row = _row(_server(), [
        _span(2, 10, 60, bucket="espn"),
        _phase(3, 10, 20, "connect", parent=2),
        _phase(4, 20, 30, "tls", parent=2),
        _phase(5, 30, 31, "send", parent=2),
        _phase(6, 31, 51, "reply", parent=2),
        _phase(7, 51, 58, "receive", parent=2),
    ])

    # The parts are what they were without phases; 58-60 is in the call but no phase.
    assert row["parts"] == {"espn": 50.0, "app": 50.0}
    assert row["network"] == {"espn.connect": 10.0, "espn.tls": 10.0, "espn.send": 1.0,
                              "espn.reply": 20.0, "espn.receive": 7.0, "espn.other": 2.0}
    assert row["new_connections"] == {"espn": 1}
    assert row["calls"] == {"espn": 1}  # phases are not calls


@pytest.mark.unit
def test_a_failed_connect_keeps_its_time_but_opened_no_connection():
    row = _row(_server(), [
        _span(2, 10, 60, bucket="espn"),
        _phase(3, 10, 20, "connect", parent=2, failed=True),
        _phase(4, 20, 25, "connect", parent=2),
        _phase(5, 25, 60, "reply", parent=2),
    ])

    assert row["network"] == {"espn.connect": 15.0, "espn.reply": 35.0}
    assert row["new_connections"] == {"espn": 1}


@pytest.mark.unit
def test_a_kept_alive_call_has_no_connect_and_a_retrys_pause_is_no_phase():
    row = _row(_server(), [
        _span(2, 0, 50, bucket="espn"),
        _phase(3, 0, 20, "reply", parent=2),
        # 20-30: the retry's pause
        _phase(4, 30, 50, "reply", parent=2),
    ])

    assert row["parts"] == {"espn": 50.0, "app": 50.0}
    assert row["network"] == {"espn.reply": 40.0, "espn.other": 10.0}
    assert row["new_connections"] == {}


@pytest.mark.unit
def test_overlapping_calls_share_their_buckets_moment_among_their_phases():
    row = _row(_server(), [
        _span(2, 0, 40, bucket="espn"),
        _phase(3, 0, 40, "reply", parent=2),
        _span(4, 20, 60, bucket="espn"),
        _phase(5, 20, 60, "receive", parent=4),
        _span(6, 20, 40, bucket="postgres"),
    ])

    # 0-20 ESPN replying; 20-40 ESPN and Postgres (10 each), ESPN's 10 split 5/5; 40-60 ESPN receiving
    assert row["parts"] == {"espn": 50.0, "postgres": 10.0, "app": 40.0}
    assert row["network"] == {"espn.reply": 25.0, "espn.receive": 25.0}
    assert sum(row["parts"].values()) == pytest.approx(row["duration_ms"])


@pytest.mark.unit
def test_a_read_that_joined_one_in_flight_is_shared_time():
    first, joiner = _span(2, 0, 50, bucket="espn"), _span(3, 5, 50, bucket="espn", phase="shared")
    row = _row(_server(), [first, _phase(4, 0, 30, "reply", parent=2), _phase(5, 30, 45, "receive", parent=2),
                           joiner])

    # 0-5 the first call alone; 5-50 both, ESPN's moment split between the first's phase (or none) and shared
    assert row["parts"] == {"espn": 50.0, "app": 50.0}
    assert row["network"] == {"espn.reply": 17.5, "espn.receive": 7.5, "espn.shared": 22.5, "espn.other": 2.5}
    assert row["calls"] == {"espn": 2}


@pytest.mark.unit
def test_a_buckets_phases_add_up_to_its_part_and_a_bucket_without_any_is_left_out():
    row = _row(_server(), [
        _span(2, 0, 40, bucket="espn"),
        _phase(3, 5, 35, "reply", parent=2),
        _span(4, 20, 60, bucket="postgres"),
    ])

    espn = {key: ms for key, ms in row["network"].items() if key.startswith("espn.")}
    assert sum(espn.values()) == pytest.approx(row["parts"]["espn"])
    assert set(row["network"]) == {"espn.reply", "espn.other"}  # Postgres has no phases


@pytest.mark.unit
def test_phases_outside_an_outside_call_are_left_out():
    # An SDK call nobody wrapped in timed(): its phases are our own code's time, not a bucket's.
    row = _row(_server(), [_phase(2, 10, 30, "reply", parent=1), _phase(3, 30, 40, "connect", parent=1)])

    assert row["parts"] == {"app": 100.0}
    assert row["network"] == {} and row["new_connections"] == {}


# ---- time on our own wire ----

@pytest.mark.unit
def test_each_query_and_command_is_on_the_wire_for_one_round_trip():
    row = _row(_server(), [
        # One DB operation (checkout to last row) with two queries in it.
        _span(2, 10, 30, bucket="postgres", kind=SpanKind.INTERNAL),
        _span(3, 12, 16, bucket="postgres", parent=2),
        _span(4, 20, 24, bucket="postgres", parent=2),
        _span(5, 40, 42, bucket="redis"),
        # A command quicker than the measured round trip is all wire, never more.
        _span(6, 50, 50.5, bucket="redis"),
    ], trips={"postgres": 1.0, "redis": 0.8})

    assert row["parts"] == {"postgres": 20.0, "redis": 2.5, "app": 77.5}
    assert row["wire"] == {"postgres": 2.0, "redis": 1.3}
    assert row["request_key"] == key_of(1) and gave_out(row["request_key"])


@pytest.mark.unit
def test_a_key_that_we_never_gave_out_is_known_as_such():
    ours = key_of(0x0F1A2B3C4D5E6F70)
    assert ours.startswith("0f1a2b3c4d5e") and gave_out(ours)
    assert not gave_out(f"{int(ours, 16) ^ 1:016x}") and not gave_out(f"1{ours[1:]}")


@pytest.mark.unit
def test_without_a_measured_round_trip_nothing_is_counted_on_the_wire():
    row = _row(_server(), [_span(2, 10, 20, bucket="postgres"), _span(3, 30, 32, bucket="redis")])

    assert row["wire"] == {}


@pytest.mark.unit
def test_a_service_call_is_on_the_wire_beyond_the_time_the_service_reports():
    row = _row(_server(), [
        _span(2, 10, 60, bucket="features", own_ms=30.0),
        _phase(3, 10, 12, "connect", parent=2),
        _phase(4, 12, 13, "send", parent=2),
        _phase(5, 13, 55, "reply", parent=2),
        _phase(6, 55, 58, "receive", parent=2),
        # 58-60: the client's own Python, not the wire
    ])

    # Connect 2 + send 1 + the reply's 42 less the service's 30 + receive 3.
    assert row["wire"] == {"features": 18.0}
    assert row["parts"]["features"] == 50.0


@pytest.mark.unit
def test_a_call_with_no_phases_is_on_the_wire_beyond_the_services_own_time():
    row = _row(_server(), [_span(2, 10, 60, bucket="features", own_ms=40.0)])

    assert row["wire"] == {"features": 10.0}


@pytest.mark.unit
def test_a_service_that_reports_no_time_has_only_its_transfers_on_the_wire():
    row = _row(_server(), [
        _span(2, 10, 60, bucket="sqlmate"),
        _phase(3, 10, 12, "connect", parent=2),
        _phase(4, 12, 55, "reply", parent=2),
        _phase(5, 55, 58, "receive", parent=2),
    ])

    assert row["wire"] == {"sqlmate": 5.0}


@pytest.mark.unit
def test_outside_calls_are_never_on_our_own_wire():
    row = _row(_server(), [
        _span(2, 10, 60, bucket="espn"),
        _phase(3, 10, 30, "connect", parent=2),
        _phase(4, 30, 60, "reply", parent=2),
        _span(5, 60, 70, bucket="clerk"),
    ], trips={"postgres": 1.0, "espn": 5.0})

    assert row["wire"] == {}


@pytest.mark.unit
def test_a_query_beside_an_outside_call_puts_only_its_share_on_the_wire():
    # 10-20: Postgres and ESPN at once, so Postgres has 5 ms of it; a fifth of the query is a trip.
    row = _row(_server(), [_span(2, 10, 20, bucket="postgres"), _span(3, 10, 20, bucket="espn")],
               trips={"postgres": 2.0})

    assert row["parts"]["postgres"] == 5.0
    assert row["wire"] == {"postgres": 1.0}


@pytest.mark.unit
def test_the_process_round_trip_is_used_by_default():
    before = request_timing._round_trips.get("postgres")
    set_round_trip("postgres", 3.0)
    try:
        row = summarize(_server(), [_span(2, 10, 20, bucket="postgres")], service="api",
                        version=None, keep_trace_id=False)
    finally:
        set_round_trip("postgres", before)
    assert row["wire"] == {"postgres": 3.0}


# ---- the rollup and the sampler, on a provider of their own ----

def _tracer(sink, rollup=None):
    provider = TracerProvider(sampler=_RequestSampler())
    provider.add_span_processor(rollup or RequestRollup(sink))
    return provider.get_tracer("test")


def _start_request(tracer, context=None):
    return tracer.start_as_current_span(
        "GET", context=context, kind=SpanKind.SERVER,
        attributes={REQUEST_ATTR: True, "http.request.method": "GET"},
    )


@pytest.mark.unit
def test_the_rollup_hands_over_each_request_with_its_own_spans():
    finished = []
    rollup = RequestRollup(lambda server, spans: finished.append((server, spans)))
    tracer = _tracer(None, rollup)

    with tracer.start_as_current_span("startup query", kind=SpanKind.CLIENT):
        pass  # outside any request: not recorded
    with _start_request(tracer) as server:
        with tracer.start_as_current_span("GET espn", kind=SpanKind.CLIENT, attributes={BUCKET_ATTR: "espn"}):
            with tracer.start_as_current_span("espn slot", attributes={BUCKET_ATTR: "wait"}):
                pass
        server.set_attribute("http.route", "/v1/things/{thing_id}")
    with _start_request(tracer):
        with tracer.start_as_current_span("SELECT", kind=SpanKind.CLIENT, attributes={BUCKET_ATTR: "postgres"}):
            pass

    assert [sorted(s.name for s in spans) for _, spans in finished] == [["GET espn", "espn slot"], ["SELECT"]]
    assert finished[0][0].attributes["http.route"] == "/v1/things/{thing_id}"
    assert rollup._open == {} and rollup._request_of == {}  # nothing held once requests end


@pytest.mark.unit
def test_a_span_that_outlives_its_request_is_left_out():
    finished = []
    tracer = _tracer(lambda server, spans: finished.append(spans))

    with _start_request(tracer):
        straggler = tracer.start_span("background", attributes={BUCKET_ATTR: "espn"})
    straggler.end()

    assert finished == [[]]


@pytest.mark.unit
def test_the_rollup_keeps_at_most_the_first_spans_of_a_huge_request():
    finished = []
    tracer = _tracer(lambda server, spans: finished.append(spans))

    with _start_request(tracer):
        for _ in range(MAX_SPANS_PER_REQUEST + 5):
            with tracer.start_as_current_span("SELECT", kind=SpanKind.CLIENT):
                pass

    assert len(finished[0]) == MAX_SPANS_PER_REQUEST


@pytest.mark.unit
def test_the_sampler_records_every_request_and_exports_what_the_edge_sampled():
    tracer = _tracer(lambda server, spans: None)

    def edge(sampled: bool):
        flags = TraceFlags(TraceFlags.SAMPLED if sampled else TraceFlags.DEFAULT)
        remote = SpanContext(TRACE_ID, 0xABC, is_remote=True, trace_flags=flags)
        return trace.set_span_in_context(NonRecordingSpan(remote))

    with _start_request(tracer) as no_header:
        with tracer.start_as_current_span("child") as child:
            assert child.is_recording() and child.get_span_context().trace_flags.sampled
    assert no_header.get_span_context().trace_flags.sampled

    with _start_request(tracer, edge(sampled=True)) as traced:
        assert traced.is_recording() and traced.get_span_context().trace_flags.sampled
        assert traced.get_span_context().trace_id == TRACE_ID

    with _start_request(tracer, edge(sampled=False)) as untraced:
        with tracer.start_as_current_span("child") as child:
            assert child.is_recording() and not child.get_span_context().trace_flags.sampled
        assert untraced.is_recording() and not untraced.get_span_context().trace_flags.sampled

    with tracer.start_as_current_span("background loop") as orphan:
        assert not orphan.is_recording()
        with tracer.start_as_current_span("its query", kind=SpanKind.CLIENT) as query:
            assert not query.is_recording()


# ---- the queue ----

@pytest.mark.unit
def test_the_queue_drops_new_requests_when_full_and_counts_them():
    queue = RequestQueue(maxlen=2)
    for n in range(4):
        queue(_server(), [_span(n + 2, 0, 1)])

    assert len(queue) == 2
    assert queue.take_dropped() == 2 and queue.take_dropped() == 0
    assert len(queue.take(1)) == 1 and len(queue.take(10)) == 1 and queue.take(10) == []
