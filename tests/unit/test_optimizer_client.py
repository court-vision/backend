"""
services.optimizer_client: the stream planner, the streaming line and the trade finder asked of the
Rust service in shadow.

The Python plan is always the answer; the service is asked only with its token set, off the
caller's thread, and whatever it says (or fails to) only lands in a log line and a row for the
dashboard (ops.optimizer_shadows, queued by services.optimizer_shadows). The wire format keeps
the order of the dicts the model's rows are built from, and the comparison tells a tie (other
holders, equal on every level the planner ranks plans by) from a real difference.
"""

import asyncio
from collections import deque
from datetime import date, timedelta

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.settings import settings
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
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    return monkeypatch


def rows():
    """The dashboard rows the shadow queued, taken off the queue."""
    return optimizer_shadows._take(100)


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
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["answered"], row["fields"]) == ("stream_plan", "same", "python", [])
    assert row["context"] == {"caller": "test"} and row["detail"]["spots"] == 2 and row["service_ms"] is None
    assert row["python_ms"] == parity["python_ms"] and row["rust_ms"] == parity["rust_ms"]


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
    [row] = rows()
    assert (row["outcome"], row["fields"]) == ("mismatch", ["adds"])
    assert row["detail"]["python_value"] == parity["python_value"]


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
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["error"], row["rust_ms"]) == \
        ("stream_plan", "failed", "ConnectError", None)
    assert row["detail"] == {"message": "no route to features"} and row["python_ms"] is not None


@pytest.mark.unit
def test_comparisons_past_the_queue_are_skipped(shadow):
    shadow.setattr(oc, "_queued", oc.SHADOW_QUEUE)
    shadow.setattr(oc, "request_plan", lambda payload: pytest.fail("the service was asked"))
    with capture_logs() as logs:
        oc.plan_streams(HOLDERS, CANDIDATES, REST, SLOTS, **KW)
    assert [e["event"] for e in logs] == ["optimizer_shadow_skipped"]
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["detail"]) == ("stream_plan", "skipped", {"queued": oc.SHADOW_QUEUE})
    assert row["python_ms"] is not None and row["rust_ms"] is None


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


@pytest.mark.unit
def test_lines_compare_as_same_or_mismatch():
    line = oc.line_to_json(sl.matchup_line(ROSTER, FREE, *WEEKS[1][:1], LINE_SLOTS, WEEKS[1][1]))
    assert line["lanes"] and line["worth"][0] == [1, line["worth"][0][1]]
    assert oc.compare_line(line, dict(line)) == ("same", [])
    assert oc.compare_line(line, {**line, "games": line["games"] + 1e-9}) == ("same", [])
    assert oc.compare_line(line, {**line, "line": 0.1, "worth_running": 9}) == ("mismatch", ["worth_running", "line"])
    assert oc.compare_line(line, {**line, "worth": [[1, -1.0]]}) == ("mismatch", ["worth"])


def python_lines():
    return [sl.matchup_line(ROSTER, FREE, days, LINE_SLOTS, adds) for days, adds in WEEKS]


@pytest.mark.unit
def test_the_whole_window_is_asked_once_and_each_matchup_compared(shadow):
    asked = []

    def service(payload):
        asked.append(payload)
        return {"matchups": [oc.line_to_json(x) for x in python_lines()], "solves": 9, "ms": 12.5}

    shadow.setattr(oc, "request_line", service)
    with capture_logs() as logs:
        oc.shadow_line(ROSTER, FREE, WEEKS, LINE_SLOTS, python_lines(), 80.0, context={"caller": "test"})
    assert asked == [oc.line_request(ROSTER, FREE, WEEKS, LINE_SLOTS)]
    [parity] = [e for e in logs if e["event"] == "optimizer_parity"]
    assert (parity["endpoint"], parity["verdict"], parity["mismatched"], parity["log_level"]) == \
        ("stream_line", "same", [], "info")
    assert (parity["matchups"], parity["solves"], parity["service_ms"], parity["caller"]) == (2, 9, 12.5, "test")
    assert oc._queued == 0
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["python_ms"], row["service_ms"]) == ("stream_line", "same", 80.0, 12.5)
    assert row["detail"]["matchups"] == 2 and row["detail"]["python_lines"] == parity["python_lines"]


@pytest.mark.unit
def test_a_matchup_answered_otherwise_is_a_warning_naming_it(shadow):
    def service(payload):
        lines = [oc.line_to_json(x) for x in python_lines()]
        return {"matchups": [lines[0], {**lines[1], "base": lines[1]["base"] + 0.1}]}

    shadow.setattr(oc, "request_line", service)
    with capture_logs() as logs:
        oc.shadow_line(ROSTER, FREE, WEEKS, LINE_SLOTS, python_lines(), 80.0)
    [parity] = [e for e in logs if e["event"] == "optimizer_parity"]
    assert (parity["verdict"], parity["mismatched"], parity["fields"], parity["log_level"]) == \
        ("mismatch", [1], ["base"], "warning")
    [row] = rows()
    assert (row["outcome"], row["fields"], row["detail"]["mismatched"], row["service_ms"]) == \
        ("mismatch", ["base"], [1], None)


@pytest.mark.unit
def test_a_line_service_that_fails_or_a_missing_token_changes_nothing(shadow):
    def down(payload):
        raise httpx.ReadTimeout("too slow")

    shadow.setattr(oc, "request_line", down)
    with capture_logs() as logs:
        oc.shadow_line(ROSTER, FREE, WEEKS, LINE_SLOTS, python_lines(), 80.0, context={"caller": "test"})
    [failed] = [e for e in logs if e["event"] == "optimizer_shadow_failed"]
    assert (failed["endpoint"], failed["error"], failed["caller"]) == ("stream_line", "ReadTimeout", "test")
    assert oc._queued == 0
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["error"], row["python_ms"]) == \
        ("stream_line", "failed", "ReadTimeout", 80.0)
    shadow.setattr(settings, "features_token", None)
    shadow.setattr(oc, "request_line", lambda payload: pytest.fail("the service was asked"))
    oc.shadow_line(ROSTER, FREE, WEEKS, LINE_SLOTS, python_lines(), 80.0)


@pytest.mark.unit
def test_the_line_request_carries_the_token_to_its_own_route():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"matchups": []})

    client = httpx.Client(base_url="http://features.test:8080", transport=httpx.MockTransport(handler))
    original, oc._client = oc._client, client
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings, "features_token", SecretStr("t0ken"))
            assert oc.request_line({"days": []}) == {"matchups": []}
    finally:
        oc._client = original
    assert sent[0].url.path == oc.LINE_PATH and sent[0].headers["authorization"] == "Bearer t0ken"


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
def test_the_trade_search_is_asked_in_shadow_and_compared(shadow):
    lg = fit_league()
    _patch(shadow, lg, FAS)
    asked = []

    def service(payload):
        asked.append(payload)
        return {**rust_answer(lg, FAS), "ms": 3.5}

    shadow.setattr(oc, "request_trades", service)
    with capture_logs() as logs:
        out = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    assert out["trades"]
    assert asked == [oc.trades_request(lg, TRADE_WEEKS, TRADE_MON, FAS, 2, 4).payload]
    [parity] = [e for e in logs if e["event"] == "optimizer_parity"]
    assert (parity["endpoint"], parity["verdict"], parity["fields"], parity["log_level"]) == \
        ("trades_find", "same", [], "info")
    assert (parity["service_ms"], parity["team_id"], parity["rosters"]) == (3.5, 7, 4)
    assert parity["python_trades"] == parity["rust_trades"] == len(out["trades"]) and oc._queued == 0
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["service_ms"], row["context"]["team_id"]) == \
        ("trades_find", "same", 3.5, 7)
    assert row["detail"]["rosters"] == 4 and row["python_ms"] == parity["python_ms"]


@pytest.mark.unit
def test_trades_found_otherwise_are_a_warning_naming_what_differs(shadow):
    lg = fit_league()
    _patch(shadow, lg, FAS)

    def service(payload):
        answer = rust_answer(lg, FAS)
        answer["trades"][0]["you"] += 0.5
        return {**answer, "lineups_valued": answer["lineups_valued"] + 1}

    shadow.setattr(oc, "request_trades", service)
    with capture_logs() as logs:
        asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    [parity] = [e for e in logs if e["event"] == "optimizer_parity"]
    assert (parity["verdict"], parity["fields"], parity["log_level"]) == \
        ("mismatch", ["trades", "lineups_valued"], "warning")
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["fields"]) == ("trades_find", "mismatch", ["trades", "lineups_valued"])


@pytest.mark.unit
def test_a_trade_service_that_fails_or_a_missing_token_changes_nothing(shadow):
    lg = fit_league()
    _patch(shadow, lg, FAS)

    def down(payload):
        raise httpx.ReadTimeout("too slow")

    shadow.setattr(oc, "request_trades", down)
    with capture_logs() as logs:
        out = asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))
    assert out["trades"]
    [failed] = [e for e in logs if e["event"] == "optimizer_shadow_failed"]
    assert (failed["endpoint"], failed["error"], failed["team_id"]) == ("trades_find", "ReadTimeout", 7)
    assert oc._queued == 0
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["error"], row["context"]["team_id"]) == \
        ("trades_find", "failed", "ReadTimeout", 7)
    shadow.setattr(settings, "features_token", None)
    shadow.setattr(oc, "request_trades", lambda payload: pytest.fail("the service was asked"))
    asyncio.run(lms.find_trades(7, _league_info(), today=TRADE_MON))


@pytest.mark.unit
def test_the_trades_request_carries_the_token_to_its_own_route():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"trades": []})

    client = httpx.Client(base_url="http://features.test:8080", transport=httpx.MockTransport(handler))
    original, oc._client = oc._client, client
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings, "features_token", SecretStr("t0ken"))
            assert oc.request_trades({"days": 0}) == {"trades": []}
    finally:
        oc._client = original
    assert sent[0].url.path == oc.TRADES_PATH and sent[0].headers["authorization"] == "Bearer t0ken"
