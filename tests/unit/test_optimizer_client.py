"""
services.optimizer_client: the stream planner, the streaming line and the trade finder answered by
the Rust service, with Python as the fallback.

The service is asked only with its token set. Its answer is the answer, read back into Python's
own shapes; a call that fails, or an answer that doesn't read back, is a log line and a row for the
dashboard (ops.optimizer_shadows, queued by services.optimizer_shadows), and Python answers. The
wire format keeps the order of the dicts the model's rows are built from. Every call is a
`features` span, so the Latency page counts the service's time apart from our own code.
"""

import asyncio
from collections import deque
from datetime import date, timedelta

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.request_timing import BUCKET_ATTR, SERVICE_MS_ATTR
from core.settings import settings
from services import fantasy_client
from services import league_moves as lm
from services import league_moves_service as lms
from services import league_projection as lp
from services import optimizer_client as oc
from services import optimizer_shadows
from services import streaming_line as sl
from services.multi_stream_planner import Streamer, plan_streams
from services.stream_planner import DayPlayer
from tests.unit.test_league_moves import (
    DEPTH_FAS,
    FAS,
    MON as TRADE_MON,
    WEEKS as TRADE_WEEKS,
    _league_info,
    _patch,
    depth_league,
    fit_league,
)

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


@pytest.fixture
def shadow(monkeypatch):
    """The service set up (its address and token), and an empty dashboard queue. The league routes
    (engine prices, `services.fantasy_client`) are switched off: these tests are the step after them,
    Rust on Python's prices."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(fantasy_client, "RUST_ANSWERS", frozenset())
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    return monkeypatch


def rows():
    """The dashboard rows queued, taken off the queue."""
    return optimizer_shadows._take(100)


def python_plan():
    return plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)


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
    plan = python_plan()
    assert plan.adds > 0
    assert oc.plan_from_json(oc.plan_to_json(plan)) == plan


@pytest.mark.unit
def test_without_the_token_or_off_the_list_python_plans(shadow):
    shadow.setattr(oc, "request_plan", lambda payload, timeout: pytest.fail("the service was asked"))
    shadow.setattr(oc, "RUST_ANSWERS", frozenset({"stream_line", "trades_find"}))
    assert oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW) == python_plan()
    shadow.setattr(oc, "RUST_ANSWERS", frozenset({"stream_plan"}))
    shadow.setattr(settings, "features_token", None)
    assert not oc.enabled()
    assert oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW) == python_plan()
    assert rows() == []


@pytest.mark.unit
def test_rust_answers_the_plan(shadow):
    asked = []
    # a plan Python would not make (no adds), so the answer is plainly the service's
    theirs = {**oc.plan_to_json(python_plan()), "adds": 0}

    def service(payload, timeout):
        asked.append((payload, timeout))
        return theirs

    shadow.setattr(oc, "request_plan", service)
    with capture_logs() as logs:
        plan = oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    assert plan == oc.plan_from_json(theirs) and plan.adds == 0
    [(payload, timeout)] = asked
    assert payload == oc.plan_request(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    # a plan at the planner's time limit still comes back
    assert timeout.read == 10.0 + oc.PLAN_MARGIN_S and timeout.connect == 0.5
    [answered] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert (answered["endpoint"], answered["spots"], answered["candidates"], answered["days"],
            answered["caller"]) == ("stream_plan", 2, 2, 3, "test")
    assert rows() == []


def _null_value(plan):
    plan["value"] = None
    return plan


def _null_marginal(plan):
    plan["marginals"][0][0] = None
    return plan


@pytest.mark.unit
@pytest.mark.parametrize("answer, error", [
    (httpx.ConnectError("no route to features"), "ConnectError"),
    (httpx.ReadTimeout("too slow"), "ReadTimeout"),
    (lambda plan: {**plan, "spots": plan["spots"][:1]}, "ValueError"),     # a spot short
    (lambda plan: {**plan, "spots": [row[:1] for row in plan["spots"]]}, "ValueError"),  # days short
    (lambda plan: {k: v for k, v in plan.items() if k != "switches"}, "KeyError"),
    (_null_value, "ValueError"),           # serde_json writes a NaN as null
    (_null_marginal, "ValueError"),
])
def test_a_plan_the_service_cannot_give_is_planned_in_python(shadow, answer, error):
    def service(payload, timeout):
        if isinstance(answer, Exception):
            raise answer
        return answer(oc.plan_to_json(python_plan()))

    shadow.setattr(oc, "request_plan", service)
    with capture_logs() as logs:
        plan = oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW, context={"caller": "test"})
    assert plan == python_plan()
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["caller"], failed["log_level"]) == \
        ("stream_plan", error, "test", "warning")
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["answered"], row["error"], row["detail"]["fallback"]) == \
        ("stream_plan", "failed", "python", error, "python")


@pytest.mark.unit
def test_answer_plan_leaves_pythons_plan_to_the_caller(shadow):
    """`answer_plan` plans nothing itself: None on a failed call (the caller plans in Python, on
    the CPU pool), the service's plan otherwise."""
    shadow.setattr(oc, "request_plan", lambda payload, timeout: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    shadow.setattr(oc.msp, "plan_streams", lambda *a, **k: pytest.fail("answer_plan planned in Python"))
    assert oc.answer_plan(HOLDERS, CANDIDATES, REST, SLOTS, **KW) is None
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["error"]) == ("stream_plan", "failed", "ReadTimeout")
    theirs = oc.plan_to_json(plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW))
    shadow.setattr(oc, "request_plan", lambda payload, timeout: theirs)
    assert oc.answer_plan(HOLDERS, CANDIDATES, REST, SLOTS, **KW) == oc.plan_from_json(theirs)


@pytest.fixture
def spans(monkeypatch):
    """The spans the calls start, kept in memory."""
    from core import tracing
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "tracer", provider.get_tracer("test"))
    return exporter


@pytest.mark.unit
@pytest.mark.parametrize("call, path", [
    (lambda: oc.request_plan({"holders": []}, oc.LINE_TIMEOUT), oc.PLAN_PATH),
    (lambda: oc.request_line({"days": []}), oc.LINE_PATH),
    (lambda: oc.request_trades({"days": 0}), oc.TRADES_PATH),
])
def test_every_call_carries_the_token_and_is_a_features_span(spans, call, path):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(base_url="http://features.test:8080", transport=httpx.MockTransport(handler))
    original, oc._client = oc._client, client
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings, "features_token", SecretStr("t0ken"))
            assert call() == {"ok": True}
    finally:
        oc._client = original
    assert sent[0].url.path == path and sent[0].headers["authorization"] == "Bearer t0ken"
    [span] = spans.get_finished_spans()
    assert span.name == f"POST features {path}" and span.attributes[BUCKET_ATTR] == "features"


@pytest.mark.unit
@pytest.mark.parametrize("answer, own", [
    ({"matchups": [], "ms": 12.34}, 12.3),
    ({"trades": [], "ms": 20.0, "waited_ms": 5.5}, 25.5),  # a wait for a CPU is the service's own
    ({"holders": []}, None),  # a plan says no time: the call is not split
    ({"ms": "soon"}, None),
])
def test_a_call_carries_the_time_the_service_reports_for_itself(spans, answer, own):
    client = httpx.Client(base_url="http://features.test:8080",
                          transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer)))
    original, oc._client = oc._client, client
    try:
        assert oc.request_line({"days": []}) == answer
    finally:
        oc._client = original
    [span] = spans.get_finished_spans()
    assert span.attributes.get(SERVICE_MS_ATTR) == own


@pytest.mark.unit
def test_a_refused_call_is_still_a_features_span(spans):
    client = httpx.Client(base_url="http://features.test:8080",
                          transport=httpx.MockTransport(lambda request: httpx.Response(503, json={})))
    original, oc._client = oc._client, client
    try:
        with pytest.raises(httpx.HTTPStatusError):
            oc.request_line({"days": []})
    finally:
        oc._client = original
    [span] = spans.get_finished_spans()
    assert span.attributes[BUCKET_ATTR] == "features"


# ------------------------------- the streaming line (step 2) ------------------------------- #

MON = date(2026, 12, 7)


def proj(team, value, chance=1.0):
    return lp.ProjPlayer(name=f"P{value}", team=team, value=value, slots=frozenset({"UT"}), chance=chance)


ROSTER = [sl.LinePlayer(1, proj("ATL", 40), frozenset({PG, UT})), sl.LinePlayer(2, proj("BOS", 8), frozenset({UT})),
          sl.LinePlayer(3, proj("DEN", 30), frozenset({UT}), protected=True),
          sl.LinePlayer(4, proj("ATL", 50), frozenset({UT}), on_ir=True)]
FREE = [sl.LineFreeAgent(10, proj("DEN", 20, chance=0.75), frozenset({UT})),
        sl.LineFreeAgent(11, proj("BOS", 25), frozenset({PG, UT}), available_on=MON + timedelta(days=3)),
        sl.LineFreeAgent(12, proj(None, 30), frozenset({UT}))]
WEEKS = [([(MON + timedelta(days=d), frozenset({"ATL", "DEN"} if d % 2 else {"BOS", "DEN"})) for d in range(3)], 1),
         ([(MON + timedelta(days=d), frozenset({"ATL", "BOS"})) for d in range(3, 5)], 2)]
LINE_SLOTS = {UT: 2, PG: 1}


@pytest.mark.unit
def test_a_line_request_carries_each_day_s_points_and_games():
    req = oc.line_request(ROSTER, FREE, WEEKS, LINE_SLOTS, rehold_after=3)
    assert req["days"] == [(MON + timedelta(days=d)).toordinal() for d in range(5)]
    assert req["matchups"] == [{"start": 0, "end": 3, "adds": 1}, {"start": 3, "end": 5, "adds": 2}]
    assert req["slot_counts"] == [[UT, 2], [PG, 1]]
    assert (req["rehold_after"], req["max_lanes"], req["time_limit"]) == (3, sl.MAX_LANES, None)
    one, _, locked, hurt = req["players"]
    assert one == {"player_id": 1, "per_game": 40.0, "eligible": [PG, UT], "protected": False, "on_ir": False,
                   "values": [0.0, 40.0, 0.0, 40.0, 40.0]}
    assert locked["protected"] and hurt["on_ir"]
    den, bos, no_team = req["free_agents"]
    assert den["values"] == [15.0, 15.0, 15.0, 0.0, 0.0] and den["games"] == [0.75, 0.75, 0.75, 0.0, 0.0]
    assert bos["available_on"] == (MON + timedelta(days=3)).toordinal() and bos["games"] == [1.0, 0.0, 1.0, 1.0, 1.0]
    assert no_team["values"] == [0.0] * 5 and no_team["games"] == [0.0] * 5


def python_lines():
    return [sl.matchup_line(ROSTER, FREE, days, LINE_SLOTS, adds) for days, adds in WEEKS]


@pytest.mark.unit
def test_a_line_comes_back_from_the_wire_as_python_s_own():
    lines = python_lines()
    assert lines[1].lanes and lines[1].worth
    assert [oc.line_from_json(oc.line_to_json(x)) for x in lines] == lines


@pytest.mark.unit
def test_rust_answers_the_whole_window_in_one_call(shadow):
    asked = []

    def service(payload, **_):
        asked.append(payload)
        return {"matchups": [oc.line_to_json(x) for x in python_lines()], "solves": 9, "ms": 12.5}

    shadow.setattr(oc, "request_line", service)
    with capture_logs() as logs:
        lines = oc.answer_line(ROSTER, FREE, WEEKS, LINE_SLOTS, context={"caller": "test"})
    assert lines == python_lines()
    assert asked == [oc.line_request(ROSTER, FREE, WEEKS, LINE_SLOTS)]
    [answered] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert (answered["endpoint"], answered["matchups"], answered["solves"], answered["service_ms"],
            answered["caller"]) == ("stream_line", 2, 9, 12.5, "test")
    assert rows() == []


@pytest.mark.unit
@pytest.mark.parametrize("answer, error", [
    (httpx.ReadTimeout("too slow"), "ReadTimeout"),
    ({"matchups": []}, "ValueError"),                  # a line short
    ({"matchups": [{"days": 3}, {"days": 2}]}, "KeyError"),
])
def test_a_line_service_that_fails_leaves_python_to_answer(shadow, answer, error):
    def service(payload, **_):
        if isinstance(answer, Exception):
            raise answer
        return answer

    shadow.setattr(oc, "request_line", service)
    with capture_logs() as logs:
        assert oc.answer_line(ROSTER, FREE, WEEKS, LINE_SLOTS, context={"caller": "test"}) is None
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["caller"], failed["log_level"]) == \
        ("stream_line", error, "test", "warning")
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["answered"], row["error"], row["detail"]["fallback"]) == \
        ("stream_line", "failed", "python", error, "python")


@pytest.mark.unit
@pytest.mark.parametrize("field", ["games", "low_games", "base", "worth"])
def test_a_line_answer_with_a_null_number_leaves_python_to_answer(shadow, field):
    # serde_json writes a NaN or an infinity as null: such a line fails here, not later in the route
    wire = [oc.line_to_json(x) for x in python_lines()]
    if field == "worth":
        wire[1]["worth"][0][1] = None
    else:
        wire[1][field] = None
    shadow.setattr(oc, "request_line", lambda payload, **_: {"matchups": wire, "solves": 9, "ms": 1.0})
    assert oc.answer_line(ROSTER, FREE, WEEKS, LINE_SLOTS) is None
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["answered"], row["error"]) == \
        ("stream_line", "failed", "python", "ValueError")


@pytest.mark.unit
@pytest.mark.parametrize("ms", ["12.5", float("nan"), "absent"])
def test_an_odd_service_time_never_fails_a_line(shadow, ms):
    answer = {"matchups": [oc.line_to_json(x) for x in python_lines()], "solves": 9}
    if ms != "absent":
        answer["ms"] = ms
    shadow.setattr(oc, "request_line", lambda payload, **_: answer)
    with capture_logs() as logs:
        assert oc.answer_line(ROSTER, FREE, WEEKS, LINE_SLOTS) == python_lines()
    [answered] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert answered["service_ms"] is None
    assert rows() == []


@pytest.mark.unit
def test_without_the_token_or_off_the_list_python_answers_lines(shadow):
    shadow.setattr(oc, "request_line", lambda payload, **_: pytest.fail("the service was asked"))
    shadow.setattr(oc, "RUST_ANSWERS", frozenset({"trades_find"}))
    assert oc.answer_line(ROSTER, FREE, WEEKS, LINE_SLOTS) is None
    shadow.setattr(oc, "RUST_ANSWERS", frozenset({"stream_line"}))
    shadow.setattr(settings, "features_token", None)
    assert oc.answer_line(ROSTER, FREE, WEEKS, LINE_SLOTS) is None
    assert rows() == []


# ------------------------------- the trade finder ------------------------------- #


def python_search(league, *args, **kwargs):
    """`find_trades`' answer, and the search it put in rows."""
    seen = []
    rows = lm.trades_response

    def capture(league_, inputs, raw, search):
        seen.append(search)
        return rows(league_, inputs, raw, search)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(lm, "trades_response", capture)
        out = lm.find_trades(league, *args, **kwargs)
    return out, seen[0]


@pytest.mark.unit
@pytest.mark.parametrize("make, fas, kw", [
    (fit_league, FAS, {}),
    (fit_league, FAS, {"partner": 2}),
    (depth_league, DEPTH_FAS, {"protected": frozenset({52})}),
])
def test_a_trade_search_goes_over_the_wire_and_back_unchanged(make, fas, kw):
    lg = make()
    out, search = python_search(lg, TRADE_WEEKS, TRADE_MON, fas, 2, 4, **kw)
    call = oc.trades_request(lg, TRADE_WEEKS, TRADE_MON, fas, 2, 4, **kw)
    answer = oc.search_to_json(search, call)
    assert lm.trades_response(lg, call.inputs, call.raw, oc.search_from_json(answer, call.players)) == out
    payload = call.payload
    # every player once: the rosters searched (yours first in the league's order) and the free agents
    on_rosters = [n for r in payload["rosters"] for n in r["players"]]
    assert sorted(on_rosters + payload["free_agents"]) == list(range(len(payload["players"])))
    teams = [r["league_team_id"] for r in payload["rosters"]]
    assert teams == ([1, 2] if kw.get("partner") else [1, 2, 3, 4])
    assert payload["protected"] == sorted(kw.get("protected", ()))
    assert payload["min_total"] == pytest.approx(lm.MIN_GAIN * call.inputs.span / 7)
    for p in payload["players"]:
        assert [i for i, _ in p["ev"]] == sorted(i for i, _ in p["ev"]) and all(x > 0 for _, x in p["ev"])
        assert p["key"] == p["espn_id"]


@pytest.mark.unit
def test_a_window_without_days_goes_as_no_least_gain():
    call = oc.trades_request(fit_league(), TRADE_WEEKS, TRADE_MON, FAS, 2, 2, from_day=TRADE_MON + timedelta(days=7))
    assert (call.payload["days"], call.payload["min_total"]) == (0, None)


def rust_answer(lg, fas, **kw):
    """What the service answers when it finds what Python found."""
    _, search = python_search(lg, TRADE_WEEKS, TRADE_MON, fas, 2, 4, **kw)
    return oc.search_to_json(search, oc.trades_request(lg, TRADE_WEEKS, TRADE_MON, fas, 2, 4, **kw))


@pytest.mark.unit
def test_rust_answers_the_trade_search(shadow):
    lg = fit_league()
    _patch(shadow, lg, FAS)
    with shadow.context() as mp:
        mp.setattr(oc, "RUST_ANSWERS", frozenset())
        python = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    answer, asked = {**rust_answer(lg, FAS), "ms": 3.5}, []

    def service(payload, **_):
        asked.append(payload)
        return answer

    shadow.setattr(oc, "request_trades", service)
    shadow.setattr(lm, "find_trades", lambda *a, **k: pytest.fail("Python searched"))
    with capture_logs() as logs:
        out = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    assert out == python and out["trades"]
    # the same question, with every two-player trade up to RUST_VALUED valued in full
    expected = oc.trades_request(lg, TRADE_WEEKS, TRADE_MON, FAS, 2, 4, valued=oc.RUST_VALUED).payload
    assert asked == [expected] and expected["valued"] == oc.RUST_VALUED
    [answered] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert (answered["endpoint"], answered["service_ms"], answered["team_id"], answered["rosters"]) == \
        ("trades_find", 3.5, 7, 4)
    assert answered["trades"] == len(out["trades"])
    [found] = [e for e in logs if e["event"] == "league_trades_found"]
    assert found["engine"] == "rust"
    assert rows() == []


@pytest.mark.unit
@pytest.mark.parametrize("failure, error", [
    (httpx.ReadTimeout("too slow"), "ReadTimeout"),
    (httpx.HTTPStatusError("400", request=httpx.Request("POST", "http://f"),
                           response=httpx.Response(400)), "HTTPStatusError"),
    ({"trades": [{"partner": 2}]}, "KeyError"),            # an answer that can't be read back
])
def test_a_trade_service_that_fails_leaves_python_to_search(shadow, failure, error):
    lg = fit_league()
    _patch(shadow, lg, FAS)

    def service(payload, **_):
        if isinstance(failure, Exception):
            raise failure
        return failure

    with shadow.context() as mp:
        mp.setattr(oc, "RUST_ANSWERS", frozenset())
        python = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    shadow.setattr(oc, "request_trades", service)
    with capture_logs() as logs:
        out = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    assert out == python and out["trades"]
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["team_id"], failed["log_level"]) == \
        ("trades_find", error, 7, "warning")
    [found] = [e for e in logs if e["event"] == "league_trades_found"]
    assert found["engine"] == "python"
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["answered"], row["error"], row["context"]["team_id"]) == \
        ("trades_find", "failed", "python", error, 7)


@pytest.mark.unit
def test_an_odd_service_time_never_fails_a_trade_search(shadow):
    lg = fit_league()
    _patch(shadow, lg, FAS)
    with shadow.context() as mp:
        mp.setattr(oc, "RUST_ANSWERS", frozenset())
        python = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    answer = {**rust_answer(lg, FAS), "ms": "3.5"}
    shadow.setattr(oc, "request_trades", lambda payload, **_: answer)
    shadow.setattr(lm, "find_trades", lambda *a, **k: pytest.fail("Python searched"))
    with capture_logs() as logs:
        assert asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON)) == python
    [answered] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert answered["service_ms"] is None
    assert rows() == []


@pytest.mark.unit
def test_without_the_token_or_off_the_list_python_searches(shadow):
    lg = fit_league()
    _patch(shadow, lg, FAS)
    shadow.setattr(oc, "request_trades", lambda payload, **_: pytest.fail("the service was asked"))
    shadow.setattr(oc, "RUST_ANSWERS", frozenset({"stream_line"}))
    assert asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))["trades"]
    shadow.setattr(oc, "RUST_ANSWERS", frozenset({"trades_find"}))
    shadow.setattr(settings, "features_token", None)
    assert asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))["trades"]
    assert rows() == []


@pytest.mark.unit
def test_a_search_neither_finder_can_start_is_refused_before_asking(shadow):
    from core.errors import BadRequestError

    lg = fit_league()
    _patch(shadow, lg, FAS)
    shadow.setattr(oc, "request_trades", lambda payload, **_: pytest.fail("the service was asked"))
    with pytest.raises(BadRequestError) as e:
        asyncio.run(lms.find_trades(7, _league_info(), partner=1, today=TRADE_MON))
    assert e.value.error_code == "LEAGUE_MOVE_BAD_PARTNER"
    assert rows() == []
