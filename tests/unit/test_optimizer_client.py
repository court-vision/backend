"""
services.optimizer_client: the stream planner asked of the Rust service in shadow.

The Python plan is always the answer; the service is asked only with its token set, off the
caller's thread, and whatever it says (or fails to) only lands in a log line. The wire format keeps
the order of the dicts the model's rows are built from, and the comparison tells a tie (other
holders, equal on every level the planner ranks plans by) from a real difference.
"""

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.settings import settings
from services import optimizer_client as oc
from services.multi_stream_planner import Streamer, plan_streams
from services.stream_planner import DayPlayer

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


class Inline:
    """An executor that runs the shadow call at once, on the caller's thread."""

    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def shadow(monkeypatch):
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(oc, "_executor", Inline())
    monkeypatch.setattr(oc, "_queued", 0)
    return monkeypatch


@pytest.mark.unit
def test_the_request_keeps_the_order_the_model_is_built_in():
    req = oc.plan_request(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    assert req["slot_counts"] == [[UT, 2], [PG, 1], [C, 1]]
    assert req["position_room"] == [[5, [1, 1, 0]], [1, [2, 2, 2]]]
    assert [h["player_id"] for h in req["holders"]] == [1, 2]
    assert req["holders"][1] == {"player_id": 2, "values": [0.0, 0.0, 0.0], "eligible": [UT], "available_from": 0,
                                 "position": 5, "no_add": [], "kept": [0]}
    assert req["candidates"][1]["eligible"] == [PG, G, UT] and req["candidates"][1]["no_add"] == [2]
    assert req["rest_by_day"][0] == [{"player_id": 99, "value": 30.0, "eligible": [PG, G, UT]}]
    assert (req["adds"], req["day_limits"], req["rehold_after"], req["time_limit"]) == (2, [1, None, 1], 2, 10.0)


@pytest.mark.unit
def test_a_plan_goes_over_the_wire_and_back_unchanged():
    plan = plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    assert plan.adds > 0
    assert oc.plan_from_json(oc.plan_to_json(plan)) == plan


@pytest.mark.unit
def test_plans_compare_as_same_tie_or_mismatch():
    plan = oc.plan_to_json(plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW))
    assert oc.compare(plan, dict(plan)) == ("same", [])
    assert oc.compare(plan, {**plan, "value": plan["value"] + 1e-9}) == ("same", [])
    assert oc.compare(plan, {**plan, "spots": [list(reversed(s)) for s in plan["spots"]]}) == ("tie", ["spots"])
    assert oc.compare(plan, {**plan, "value": plan["value"] + 1, "optimal": False}) == \
        ("mismatch", ["value", "optimal"])
    assert oc.compare(plan, {**plan, "hold_values": [v + 1 for v in plan["hold_values"]]}) == \
        ("mismatch", ["hold_values"])


@pytest.mark.unit
def test_without_the_token_only_python_answers(monkeypatch):
    monkeypatch.setattr(settings, "features_token", None)
    monkeypatch.setattr(oc, "request_plan", lambda payload: pytest.fail("the service was asked"))
    assert not oc.enabled()
    assert oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW) == plan_streams(HOLDERS, CANDIDATES, REST, SLOTS,
                                                                                    **KW)


@pytest.mark.unit
def test_the_service_is_asked_the_same_question_and_the_verdict_logged(shadow):
    asked = []

    def service(payload):
        asked.append(payload)
        return oc.plan_to_json(plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW))

    shadow.setattr(oc, "request_plan", service)
    with capture_logs() as logs:
        plan = oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    assert plan == plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    assert asked == [oc.plan_request(HOLDERS, CANDIDATES, REST, SLOTS, **KW)]
    [parity] = [e for e in logs if e["event"] == "optimizer_parity"]
    assert parity["verdict"] == "same" and parity["caller"] == "test" and parity["spots"] == 2
    assert parity["log_level"] == "info" and oc._queued == 0


@pytest.mark.unit
def test_a_different_answer_is_a_warning_and_changes_nothing(shadow):
    def service(payload):
        return {**oc.plan_to_json(plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)), "adds": 0}

    shadow.setattr(oc, "request_plan", service)
    with capture_logs() as logs:
        plan = oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    assert plan.adds > 0
    [parity] = [e for e in logs if e["event"] == "optimizer_parity"]
    assert (parity["verdict"], parity["fields"], parity["log_level"]) == ("mismatch", ["adds"], "warning")


@pytest.mark.unit
def test_a_service_that_fails_changes_nothing(shadow):
    def down(payload):
        raise httpx.ConnectError("no route to features")

    shadow.setattr(oc, "request_plan", down)
    with capture_logs() as logs:
        plan = oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    assert plan == plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    [failed] = [e for e in logs if e["event"] == "optimizer_shadow_failed"]
    assert failed["error"] == "ConnectError" and failed["caller"] == "test" and oc._queued == 0


@pytest.mark.unit
def test_comparisons_past_the_queue_are_skipped(shadow):
    shadow.setattr(oc, "_queued", oc.SHADOW_QUEUE)
    shadow.setattr(oc, "request_plan", lambda payload: pytest.fail("the service was asked"))
    with capture_logs() as logs:
        oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    assert [e["event"] for e in logs] == ["optimizer_shadow_skipped"]


@pytest.mark.unit
def test_the_request_carries_the_token():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(base_url="http://features.test:8080", transport=httpx.MockTransport(handler))
    original, oc._client = oc._client, client
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings, "features_token", SecretStr("t0ken"))
            assert oc.request_plan({"holders": []}) == {"ok": True}
    finally:
        oc._client = original
    assert sent[0].url.path == oc.PLAN_PATH and sent[0].headers["authorization"] == "Bearer t0ken"


def _other_holder(plan: dict, request: dict) -> dict:
    """`plan` with the one spot's added player swapped for the other candidate, as another solver
    path might pick."""
    [day0] = plan["spots"][0]
    other = next(c for c in request["candidates"] if c["player_id"] != day0)
    return {**plan, "spots": [[other["player_id"]]], "value": other["values"][0],
            "switches": [{**sw, "add_id": other["player_id"]} for sw in plan["switches"]]}


@pytest.mark.unit
def test_a_tie_is_scored_the_way_the_planner_ranks_plans():
    """Points count to the nearest UNIT per player and day, as in the planner's objective: 10.004
    and 9.996 are the same 1,000 UNITs (a tie, though 0.008 apart), 10.004 and 10.006 are not (a
    mismatch, though 0.002 apart)."""
    for values, verdict in (((9.996, 10.004), ("tie", ["spots"])), ((10.004, 10.006), ("mismatch", ["value"]))):
        args = ([s(1, 0)], [s(2, values[0]), s(3, values[1])], [[]], {UT: 1})
        request = oc.plan_request(*args, adds=1)
        python = oc.plan_to_json(plan_streams(*args, adds=1))
        assert python["adds"] == 1 and python["considered"] == [2, 3]
        assert oc.compare(python, _other_holder(python, request), request) == verdict
    # without the request, half a UNIT of the plans' values is all it can go on
    assert oc.compare(python, _other_holder(python, request)) == ("tie", ["spots"])


@pytest.mark.unit
def test_a_stretch_worth_another_value_is_a_mismatch():
    request = oc.plan_request(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    plan = oc.plan_to_json(plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW))
    off = {**plan, "stretches": [[{**r, "value": 999.0} for r in s] for s in plan["stretches"]]}
    assert oc.compare(plan, dict(plan), request) == ("same", [])
    assert oc.compare(plan, off, request) == ("mismatch", ["stretches"])
