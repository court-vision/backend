"""
services.optimizer_client: the features service's client, and the stream planner answered by it.

The service is asked only with its address and token set. Its answer is read against the contract
(`typestry.features`) and is the answer, in the planner's shapes; a call that fails, or an answer that
isn't the contract's or isn't about what was sent, is a log line and a row for the dashboard (ops.optimizer_shadows, queued by services.optimizer_shadows), and raises
`unavailable()` (503, PRICING_UNAVAILABLE): nothing plans it in Python ("Facts in Python, processing
in Rust", step 7c). The wire format keeps the order of the dicts the model's rows are built from.
Every call is a `features` span, so the Latency page counts the service's time apart from our own
code.
"""

import json
from collections import deque

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from metrics_client import recording
from pydantic import SecretStr
from structlog.testing import capture_logs
from typestry import features

from cv_core.errors import ServiceUnavailableError
from core.request_timing import BUCKET_ATTR, SERVICE_MS_ATTR
from core.settings import settings
from services import optimizer_client as oc
from services import optimizer_shadows
from services.multi_stream_planner import Streamer, Switch
from services.stream_planner import DayPlayer, Stretch
from tests.features_standin import answered, heard, whole

PG, C, G, UT = 0, 4, 5, 11


def s(pid, *values, eligible=(UT,), available_from=0, position=None, no_add=(), kept=()):
    return Streamer(pid, tuple(float(v) for v in values), frozenset(eligible), available_from, position,
                    frozenset(no_add), frozenset(kept))


HOLDERS = [s(1, 5, 0, 5, position=1), s(2, 0, 0, 0, position=5, kept=(0,))]
CANDIDATES = [s(10, 20, 20, 0, eligible=(C, UT), position=5), s(11, 0, 25, 25, eligible=(PG, G, UT), position=1,
                                                                   available_from=1, no_add=(2,))]
REST = [[DayPlayer(99, 30.0, frozenset({PG, G, UT}))] for _ in range(3)]
SLOTS = {UT: 2, PG: 1, C: 1}          # out of slot id order: the order must travel as it is
ROOM = {5: [1, 1, 0], 1: [2, 2, 2]}
KW = dict(adds=2, day_limits=[1, None, 1], rehold_after=2, position_room=ROOM)

# A plan as the service answers it: spot 0 takes 10 on day 0 and 11 on day 1, spot 1 is kept.
PLAN = {
    "holder_ids": [1, 2],
    "spots": [[10, 11, 11], [2, 2, 2]],
    "stretches": [[{"player_id": 10, "start": 0, "end": 1, "value": 20.0},
                   {"player_id": 11, "start": 1, "end": 3, "value": 50.0}],
                  [{"player_id": 2, "start": 0, "end": 3, "value": 0.0}]],
    "day_values": [20.0, 25.0, 25.0],
    "value": 70.0,
    "hold_value": 10.0,
    "adds": 2,
    "switches": [{"day": 0, "spot": 0, "drop_id": 1, "add_id": 10},
                 {"day": 1, "spot": 0, "drop_id": 10, "add_id": 11}],
    "optimal": True,
    "marginals": [[20.0, 25.0, 25.0], [0.0, 0.0, 0.0]],
    "hold_values": [10.0, 0.0],
    "considered": [10, 11],
}

LINE = whole(features.LeagueLine)


@pytest.fixture
def shadow(monkeypatch):
    """The service set up (its address and token), and an empty dashboard queue."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    return monkeypatch


def rows():
    """The dashboard rows queued, taken off the queue."""
    return optimizer_shadows._take(100)


@pytest.mark.unit
def test_the_request_keeps_the_order_the_model_is_built_in():
    req = oc.plan_request(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    heard(features.STREAM_PLAN, req)
    assert req["slot_counts"] == [(UT, 2), (PG, 1), (C, 1)]
    assert req["position_room"] == [(5, [1, 1, 0]), (1, [2, 2, 2])]
    assert [h["player_id"] for h in req["holders"]] == [1, 2]
    assert req["holders"][1] == {"player_id": 2, "values": [0.0, 0.0, 0.0], "eligible": [UT], "available_from": 0,
                                 "position": 5, "no_add": [], "kept": [0]}
    assert req["candidates"][1]["eligible"] == [PG, G, UT] and req["candidates"][1]["no_add"] == [2]
    assert req["rest_by_day"][0] == [{"player_id": 99, "value": 30.0, "eligible": [PG, G, UT]}]
    assert (req["adds"], req["day_limits"], req["rehold_after"], req["time_limit"]) == (2, [1, None, 1], 2, 10.0)


@pytest.mark.unit
def test_a_plan_reads_back_in_the_planner_s_shapes():
    plan = oc.plan_of(answered(features.STREAM_PLAN, PLAN))
    assert plan.spots == ((10, 11, 11), (2, 2, 2)) and plan.gain == 60.0
    assert plan.stretches[0] == (Stretch(10, 0, 1, 20.0), Stretch(11, 1, 3, 50.0))
    assert plan.first_moves == (Switch(0, 0, 1, 10),)
    assert plan.considered == frozenset({10, 11})


@pytest.mark.unit
def test_without_the_service_set_up_a_plan_is_an_error(shadow):
    shadow.setattr(oc, "post", lambda route, body, timeout: pytest.fail("the service was asked"))
    shadow.setattr(settings, "features_token", None)
    assert not oc.enabled()
    with pytest.raises(ServiceUnavailableError) as raised:
        oc.answer_plan(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    assert raised.value.error_code == oc.PRICING_UNAVAILABLE and raised.value.status_code == 503
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["error"]) == ("stream_plan", "failed", "RuntimeError")


@pytest.mark.unit
def test_rust_answers_the_plan(shadow):
    asked = []

    def service(route, body, timeout):
        assert route is features.STREAM_PLAN
        asked.append((body, timeout))
        return answered(route, PLAN)

    shadow.setattr(oc, "post", service)
    with capture_logs() as logs, recording() as points:
        plan = oc.answer_plan(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    [point] = points
    assert (point["metric"], point["subject"], point["outcome"]) == ("features.answer", "stream_plan", "ok")
    assert point["value"] >= 0 and "detail" not in point    # a plan is the one answer without the service's own time
    assert plan == oc.plan_of(answered(features.STREAM_PLAN, PLAN))
    [(payload, timeout)] = asked
    assert payload == oc.plan_request(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    # a plan at the planner's time limit still comes back
    assert timeout.read == 10.0 + oc.PLAN_MARGIN_S and timeout.connect == 0.5
    [line] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert (line["endpoint"], line["spots"], line["candidates"], line["days"], line["caller"]) == ("stream_plan", 2, 2, 3, "test")
    assert rows() == []


def _null_value(plan):
    return {**plan, "value": None}


def _null_marginal(plan):
    return {**plan, "marginals": [[None, 25.0, 25.0], [0.0, 0.0, 0.0]]}


@pytest.mark.unit
@pytest.mark.parametrize("answer, error", [
    (httpx.ConnectError("no route to features"), "ConnectError"),
    (httpx.ReadTimeout("too slow"), "ReadTimeout"),
    (lambda plan: {**plan, "spots": plan["spots"][:1]}, "ValueError"),     # a spot short
    (lambda plan: {**plan, "spots": [row[:1] for row in plan["spots"]]}, "ValueError"),  # days short
    (lambda plan: {k: v for k, v in plan.items() if k != "switches"}, "ValidationError"),
    (_null_value, "ValidationError"),           # serde_json writes a NaN as null
    (_null_marginal, "ValidationError"),
])
def test_a_plan_the_service_cannot_give_is_an_error(shadow, answer, error):
    def service(route, body, timeout):
        if isinstance(answer, Exception):
            raise answer
        return route.read(json.dumps(answer(PLAN)))

    shadow.setattr(oc, "post", service)
    with capture_logs() as logs, recording() as points, pytest.raises(ServiceUnavailableError):
        oc.answer_plan(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    [point] = points
    assert (point["subject"], point["outcome"], point["why"]) == ("stream_plan", "failed", error)
    assert point["detail"] == {"caller": "test"}      # and not the message, which can quote an answer
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["caller"], failed["log_level"]) == \
        ("stream_plan", error, "test", "warning")
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["error"]) == ("stream_plan", "failed", error)


@pytest.fixture
def spans(monkeypatch):
    """The spans the calls start, kept in memory."""
    from core import tracing
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "tracer", provider.get_tracer("test"))
    return exporter


def _mock(handler):
    return httpx.Client(base_url="http://features.test:8080", transport=httpx.MockTransport(handler))


@pytest.mark.unit
@pytest.mark.parametrize("route, answer", [
    (features.STREAM_PLAN, PLAN),
    (features.LEAGUE_LINE, LINE),
])
def test_every_call_carries_the_token_and_is_a_features_span(spans, route, answer):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={**answer, "said": "a field this copy of the contract doesn't know"})

    original, oc._client = oc._client, _mock(handler)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings, "features_token", SecretStr("t0ken"))
            assert oc.post(route, whole(route.takes), oc.TIMEOUT) == answered(route, answer)
    finally:
        oc._client = original
    assert sent[0].url.path == route.path and sent[0].headers["authorization"] == "Bearer t0ken"
    [span] = spans.get_finished_spans()
    assert span.name == f"POST features {route.path}" and span.attributes[BUCKET_ATTR] == "features"


@pytest.mark.unit
@pytest.mark.parametrize("route, answer, own", [
    (features.LEAGUE_LINE, {**LINE, "ms": 12.34}, 12.3),
    (features.STREAM_PLAN, PLAN, None),     # a plan says no time: the call is not split
])
def test_a_call_carries_the_time_the_service_reports_for_itself(spans, route, answer, own):
    original, oc._client = oc._client, _mock(lambda request: httpx.Response(200, json=answer))
    try:
        oc.post(route, whole(route.takes), oc.TIMEOUT)
    finally:
        oc._client = original
    [span] = spans.get_finished_spans()
    assert span.attributes.get(SERVICE_MS_ATTR) == own


@pytest.mark.unit
def test_an_answer_that_is_not_the_contract_s_is_a_failed_call(spans):
    """A field gone, a null where there can be none, a word for a number: the read raises, whoever
    asked, so no caller sees half an answer."""
    for broken in ({k: v for k, v in LINE.items() if k != "matchups"}, {**LINE, "matchups": None},
                   {**LINE, "ms": "soon"}):
        original, oc._client = oc._client, _mock(lambda request: httpx.Response(200, json=broken))
        try:
            with pytest.raises(ValueError):
                oc.post(features.LEAGUE_LINE, whole(features.LineAsk), oc.TIMEOUT)
        finally:
            oc._client = original


@pytest.mark.unit
def test_a_refused_call_is_still_a_features_span(spans):
    original, oc._client = oc._client, _mock(lambda request: httpx.Response(503, json={}))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            oc.post(features.LEAGUE_LINE, whole(features.LineAsk), oc.TIMEOUT)
    finally:
        oc._client = original
    [span] = spans.get_finished_spans()
    assert span.attributes[BUCKET_ATTR] == "features"
