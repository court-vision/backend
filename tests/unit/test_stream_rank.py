"""
services.stream_rank: the streamer list and the day's swap priced and ordered by the features service
on the engine's prices (Rust plan step 4b; the Python order and swap deleted at step 7c).

The list goes as the service takes it: each free agent's ESPN and NBA ids, his game days in the
matchup from our calendar, his stored average and whether he can be added today. The answer comes
back as the list's order, the `live_*` figures and `streamer_score` (what one pickup is expected to
score). The swap sends the board's side (the drop candidates, the open seat, the position limits and
the evidence behind a drop); the rules of who may be dropped stay the backend's. An answer that
doesn't read back, a refusal or no service at all is an error (503, PRICING_UNAVAILABLE). A category
league sends its categories.
"""

import asyncio
from collections import deque
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.errors import BadRequestError, ServiceUnavailableError
from core.settings import settings
from schemas.lineup_editor import LineupPlayer, LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp
from services import daily_actions_service as das
from services import fantasy_client as fc
from services import optimizer_client as oc
from services import optimizer_shadows, stream_rank

pytestmark = pytest.mark.unit

START = date(2026, 12, 14)          # a Monday
TODAY = date(2026, 12, 15)
ENGINE = {"version": 1765267200000, "as_of": "2026-12-15", "built_at": "2026-12-15T08:00:20", "stored_run": "abc"}
PG, SG, C, UT, BE, IR = 0, 1, 4, 11, 12, 13
COUNTS = {"0": 1, "1": 1, "4": 1, "11": 1, "12": 2, "13": 1}


def run(coro):
    return asyncio.run(coro)


def fa(espn, nba, days, value, *, status="free_agent", pos=None, name=None, score=0.0):
    return StreamerPlayerResp(player_id=espn, nba_player_id=nba, name=name or f"FA {espn}", team="SAS",
                              valid_positions=["C"], avg_points_last_n=value, avg_points_season=value or 0.0,
                              games_remaining=len(days), has_b2b=False, b2b_game_count=0, game_days=list(days),
                              streamer_score=score, injured=False, acquisition_status=status, default_position_id=pos)


def pool():
    """Three free agents playing tonight (day 1); one on waivers, one the engine doesn't carry."""
    return [fa(901, 1641705, [1, 2, 4], 30.0, name="Victor Wembanyama", pos=5),
            fa(902, 202, [1, 3], 25.0, pos=1),
            fa(903, None, [1], 12.0, status="waivers")]


def rust_row(espn, values=None, *, score, day=None, projected=None):
    return {"espn_id": espn, "projected": values is not None if projected is None else projected,
            "live_values": values, "live_week": round(sum(values), 2) if values else None, "live_day": day,
            "score": score}


# Wemby first at tonight + tomorrow on a back-to-back; 902 tonight alone; 903 on his average
RUST_LIST = [rust_row(901, [28.5, 27.1, 30.0], score=55.6, day=28.5), rust_row(902, [22.0, 21.0], score=22.0, day=22.0),
             rust_row(903, score=12.0)]


def rust_answer(players=RUST_LIST, swap=None, engine=ENGINE):
    return {"players": players, "priced": sum(1 for p in players if p["projected"]), "swap": swap,
            "engine": engine, "ms": 0.4}


@pytest.fixture
def service(monkeypatch):
    """The service set up, an empty dashboard queue, and the league's scoring read without a database."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(fc, "board_scoring", lambda info, team_id=None: {"weights": {"pts": 1.0, "reb": 1.2}})
    monkeypatch.setattr(stream_rank, "get_nba_today", lambda: TODAY)

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(stream_rank, "run_db", run_db)
    monkeypatch.setattr(stream_rank, "_paused_until", 0.0)
    return monkeypatch


def unavailable():
    return pytest.raises(ServiceUnavailableError, match="pricing engine couldn't answer")


def keeping(sent, found=None):
    """A stand-in for `fantasy_client.answer` that keeps the request and answers `found` (the list)."""
    def answer(kind, body, context, check=None, on_failure=None):
        sent.update(kind=kind, body=body, context=context)
        return found if found is not None else rust_answer()
    return answer


def rank(streamers, mode=StreamerMode.DAILY, value_kind="fpts", **kw):
    target = 1 if mode == StreamerMode.DAILY else None
    return run(stream_rank.rank(streamers, SimpleNamespace(), team_id=23, mode=mode, start=START, today=TODAY,
                                on_day=TODAY, target_day=target, value_kind=value_kind, **kw))


def _status(code, error_code="STREAM_BAD_REQUEST"):
    request = httpx.Request("POST", "http://features.test:8080/v1/streamers/rank")
    return httpx.HTTPStatusError(str(code), request=request,
                                 response=httpx.Response(code, json={"error": "no", "code": error_code},
                                                         request=request))


# ---- the list ----------------------------------------------------------------------------------


def test_without_the_service_the_list_is_an_error(service):
    service.setattr(settings, "features_token", None)
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        rank(pool())


def test_the_list_goes_as_the_service_takes_it(service):
    sent = {}
    service.setattr(fc, "answer", keeping(sent))
    rank(pool(), context={"caller": "test"})
    assert sent["kind"] == "streamers_rank"
    assert sent["context"] == {"players": 3, "mode": "daily", "team_id": 23, "caller": "test"}
    body = sent["body"]
    assert (body["mode"], body["start"], body["today"], body["on_day"], body["target_day"]) == (
        "daily", "2026-12-14", "2026-12-15", "2026-12-15", 1)
    assert body["weights"] == {"pts": 1.0, "reb": 1.2} and body["swap"] is None
    # no stored average for a free agent the engine doesn't price since step 7e: he counts nothing
    assert body["players"][0] == {"espn_id": 901, "nba_id": 1641705, "game_days": [1, 2, 4], "value": None,
                                  "free_agent": True, "default_position": 5}
    assert [p["free_agent"] for p in body["players"]] == [True, True, False]
    assert body["players"][2]["nba_id"] is None


def test_a_week_s_list_names_no_day(service):
    sent = {}
    service.setattr(fc, "answer", keeping(sent))
    rank(pool(), mode=StreamerMode.WEEK)
    assert (sent["body"]["mode"], sent["body"]["target_day"]) == ("week", None)


def test_the_service_s_order_and_prices_are_the_list(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(
        players=[RUST_LIST[1], RUST_LIST[0], RUST_LIST[2]]))
    streamers = pool()
    ranked = rank(streamers)
    assert [s.player_id for s in ranked.streamers] == [902, 901, 903]
    assert ranked.as_of == date(2026, 12, 15)
    wemby = ranked.streamers[1]
    assert (wemby.live_values, wemby.live_week, wemby.live_day, wemby.streamer_score) == (
        [28.5, 27.1, 30.0], 85.6, 28.5, 55.6)
    unpriced = ranked.streamers[2]
    assert (unpriced.live_values, unpriced.live_week, unpriced.live_day, unpriced.streamer_score) == (
        None, None, None, 12.0)
    assert {id(s) for s in ranked.streamers} == {id(s) for s in streamers}     # the same rows, priced in place


def test_a_list_nobody_is_priced_in_has_no_engine_day(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(
        players=[rust_row(901, score=60.0), rust_row(902, score=25.0), rust_row(903, score=12.0)]))
    ranked = rank(pool())
    assert ranked.as_of is None and [s.streamer_score for s in ranked.streamers] == [60.0, 25.0, 12.0]


def test_without_engine_state_the_service_still_orders_the_list(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(
        players=[rust_row(901, score=60.0), rust_row(902, score=25.0), rust_row(903, score=12.0)], engine=None))
    ranked = rank(pool())
    assert ranked is not None and ranked.as_of is None


CATS = {"weights": {}, "categories": [
    {"key": "pts", "higher_is_better": True, "numerator": None, "denominator": None},
    {"key": "fg_pct", "higher_is_better": True, "numerator": "fgm", "denominator": "fga"},
    {"key": "tov", "higher_is_better": False, "numerator": None, "denominator": None}]}


def test_a_category_league_sends_its_categories(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    sent = {}
    service.setattr(fc, "answer", keeping(sent))
    rank(pool(), value_kind="cat_value")
    assert sent["body"]["weights"] == {} and sent["body"]["categories"] == CATS["categories"]


def test_a_category_league_s_list_is_the_service_s_order(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(
        players=[RUST_LIST[1], RUST_LIST[0], RUST_LIST[2]]))
    assert [s.player_id for s in rank(pool(), value_kind="cat_value").streamers] == [902, 901, 903]


def test_a_list_valued_under_another_scoring_is_an_error(service):
    # The team's scoring changed between the list's stored values and this read: one list, one scale
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    with unavailable():
        rank(pool())
    service.setattr(fc, "board_scoring", lambda info, team_id=None: {"weights": {"pts": 1.0}})
    with unavailable():
        rank(pool(), value_kind="cat_value")


def test_an_empty_list_asks_nothing(service):
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    assert rank([]) == stream_rank.Ranked([], None)


@pytest.mark.parametrize("failure", [
    _status(400),
    httpx.ConnectError("refused"),
    rust_answer(players=RUST_LIST[:2]),                                                  # one missing
    rust_answer(players=[RUST_LIST[0], RUST_LIST[0], RUST_LIST[2]]),                     # one twice
    rust_answer(players=[*RUST_LIST[:2], rust_row(999, score=1.0)]),                    # one never sent
    rust_answer(players=[rust_row(901, [28.5, 27.1], score=55.6, day=28.5), *RUST_LIST[1:]]),   # a night short
    rust_answer(players=[rust_row(901, None, score=55.6, projected=True), *RUST_LIST[1:]]),     # priced, no nights
    rust_answer(players=[rust_row(901, [28.5, 27.1, 30.0], score=float("nan"), day=28.5), *RUST_LIST[1:]]),
    rust_answer(players=[{**RUST_LIST[0], "score": "55.6"}, *RUST_LIST[1:]]),           # not a number
    rust_answer(players={}),                                                              # not a list
    rust_answer(engine=None),                                             # prices without the engine's state
])
def test_a_list_that_can_t_be_used_is_an_error(service, failure):
    def post(path, payload, timeout):
        assert path == "/v1/streamers/rank"
        if isinstance(failure, Exception):
            raise failure
        return failure

    service.setattr(oc, "post", post)
    streamers = pool()
    with capture_logs() as logs, unavailable():
        rank(streamers)
    assert all(s.live_values is None and s.streamer_score == 0.0 for s in streamers)   # left as they were
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["streamers_rank"]
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("streamers_rank", "failed")]


def test_a_coded_refusal_is_the_league_s_own_error(service):
    service.setattr(oc, "post", lambda path, payload, timeout: (_ for _ in ()).throw(_status(422, "STREAM_REFUSED")))
    with pytest.raises(BadRequestError) as raised:
        rank(pool())
    assert raised.value.error_code == "STREAM_REFUSED"


def test_a_scoring_read_that_fails_is_an_error(service):
    def broken(info, team_id=None):
        raise RuntimeError("no database")

    service.setattr(fc, "board_scoring", broken)
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        rank(pool())
    assert [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)] == [("streamers_rank", "failed")]


def test_a_timeout_pauses_the_asks_for_a_while(service):
    asked = []

    def post(path, payload, timeout):
        asked.append(path)
        raise httpx.ReadTimeout("slow")

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        for _ in range(3):
            with unavailable():
                rank(pool())
    assert asked == ["/v1/streamers/rank"]                                 # only the first waited
    # the ones turned away unasked are recorded like the timeout
    assert [e["error"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["ReadTimeout", "Paused", "Paused"]
    failed = [(r["endpoint"], r["outcome"], r["error"]) for r in optimizer_shadows._take(10)]
    assert failed == [("streamers_rank", "failed", "ReadTimeout")] + [("streamers_rank", "failed", "Paused")] * 2
    service.setattr(stream_rank, "_paused_until", 0.0)
    service.setattr(oc, "post", lambda path, payload, timeout: (_ for _ in ()).throw(_status(400)))
    for _ in range(2):
        with unavailable():
            rank(pool())
    assert stream_rank._paused_until == 0.0                                # a refusal doesn't pause


def test_the_scoring_is_the_team_s_own(monkeypatch):
    from services.player_value_service import PlayerValueService

    seen = []
    points = SimpleNamespace(is_categories=False, points=SimpleNamespace(weights={"pts": 1.0, "fg3m": 1.0, "reb": 0},
                                                                         uses_game_only_stats=False))
    monkeypatch.setattr(PlayerValueService, "scoring_for",
                        staticmethod(lambda info, team_id=None: seen.append(team_id) or points))
    assert stream_rank._scoring(None, 23) == {"weights": {"pts": 1.0, "fg3m": 1.0}}
    assert seen == [23]


# ---- the swap ----------------------------------------------------------------------------------


def roster_player(pid, slot, value, *, name=None, pos=None, nba=None, game=True, source="rolling"):
    return LineupPlayer(player_id=pid, nba_player_id=nba if nba is not None else pid * 10, name=name or f"P{pid}",
                        team="DEN", lineup_slot_id=slot, lineup_slot=str(slot), eligible_slot_ids=[PG, SG, UT, BE],
                        eligible_slots=[], has_game_today=game, avg_points=value, value_kind="fpts",
                        value_source=source, default_position_id=pos)


def board(players, limits=None):
    return LineupState(provider="espn", team_name="T", nba_date=TODAY.isoformat(), slot_counts=COUNTS,
                       players=players, roster_version="v1", fetched_at="now", position_limits=limits or {})


def full_board():
    """Six players for six seats; P12 and P13 sit on the bench without a game tonight."""
    return board([roster_player(1, PG, 40.0, name="Victor Wembanyama", pos=5),
                  roster_player(2, SG, 30.0, pos=1), roster_player(5, C, 28.0, pos=5),
                  roster_player(8, UT, 26.0, pos=2), roster_player(12, BE, 18.0, game=False, pos=1),
                  roster_player(13, BE, 15.0, game=False, pos=5)],
                 limits={"1": 3, "5": 3, "3": 0})


def daily_pool(streamers, value_kind="fpts"):
    return StreamerData(matchup_number=9, current_day_index=1, game_span=7, start_date=START,
                        end_date=date(2026, 12, 20), upcoming=False, avg_days=7, mode=StreamerMode.DAILY,
                        target_day=1, teams_with_b2b=[], streamers=streamers, value_kind=value_kind)


EVIDENCE = das.DropEvidence(season={12: 17.5, 13: 21.0})


def swap(state=None, streamers=None, evidence=EVIDENCE, protected=frozenset(), value_kind="fpts", **kw):
    return run(stream_rank.swap(state or full_board(),
                                daily_pool(streamers if streamers is not None else pool(), value_kind),
                                SimpleNamespace(), team_id=23, ir_eligible={}, evidence=evidence,
                                protected=protected, ratio=das.STREAMABLE_RATIO, **kw))


def test_the_swap_goes_as_the_service_takes_it(service):
    sent = {}
    service.setattr(fc, "answer", keeping(sent, rust_answer(swap=None)))
    swap(protected=frozenset({13}), context={"caller": "test"})
    body = sent["body"]
    assert (body["mode"], body["start"], body["today"], body["on_day"], body["target_day"]) == (
        "daily", "2026-12-14", "2026-12-15", "2026-12-15", 1)
    ask = body["swap"]
    assert ask["open_seat"] is False and ask["roster"] == [1, 2, 5, 8, 12, 13]
    # the drop candidates are the backend's: no-game bench players, never a protected one
    # no sample or projection behind one since step 7e: the service weighs him at his season price
    assert ask["drops"] == [{"espn_id": 12, "nba_id": 120, "name": "P12", "value": 18.0, "source": "rolling",
                             "default_position": 1}]
    assert ask["limits"] == {"1": 3, "5": 3}                               # a 0 limit is no limit
    assert ask["held"] == {"5": 3, "1": 2, "2": 1}
    assert (ask["ratio"], ask["evidence"], ask["min_games"]) == (das.STREAMABLE_RATIO, True, das.MIN_SAMPLE_GAMES)
    assert sent["context"] == {"players": 3, "mode": "daily", "team_id": 23, "caller": "test"}


def test_an_open_seat_sends_no_drops():
    state = board([p for p in full_board().players if p.player_id != 13])
    ask = stream_rank.swap_ask(state, ir_eligible={}, evidence=None, protected=(), ratio=0.8)
    assert ask["open_seat"] is True and ask["drops"] == [] and ask["evidence"] is False


def test_the_service_s_swap_is_the_swap(service):
    found = {"pickup": 902, "drop": 13, "drop_value": 21.0, "drop_basis": "season"}
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(swap=found))
    got = swap()
    assert got.pickup.player_id == 902 and got.drop.player_id == 13
    # the pickup carries the prices the swap was picked on
    assert (got.pickup.live_day, got.pickup.live_values, got.pickup.streamer_score) == (22.0, [22.0, 21.0], 22.0)
    assert got.drop_value == das.DropValue(21.0, True) and got.drop_value.basis == "season"


def test_without_evidence_a_drop_weighed_at_his_board_price_reads_back(service):
    """The evidence lookup failed: the service weighs a drop at his board price (the engine's per-game
    figure since step 7e)."""
    found = {"pickup": 901, "drop": 12, "drop_value": 18.0, "drop_basis": "average"}
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(swap=found))
    got = swap(evidence=None).drop_value
    assert got == das.DropValue(18.0) and (got.basis, got.words) == ("average", "18.0")


@pytest.mark.parametrize("answer", [
    # P12's rest-of-season price is 17.5 here: weighed at his average instead, a pickup could pass a
    # floor the known price holds him to
    rust_answer(swap={"pickup": 901, "drop": 12, "drop_value": 18.0, "drop_basis": "average"}),
    # with the evidence asked, a drop with no rest-of-season price is never the drop (step 7e)
    rust_answer(swap={"pickup": 901, "drop": 13, "drop_value": 4.0, "drop_basis": "average"}),
    # no engine state: the service has no prices to pick on
    rust_answer(players=[rust_row(901, score=60.0), rust_row(902, score=25.0), rust_row(903, score=12.0)],
                swap={"pickup": 901, "drop": 12, "drop_value": 18.0, "drop_basis": "average"}, engine=None),
])
def test_a_swap_off_the_prices_the_backend_holds_is_an_error(service, answer):
    service.setattr(oc, "post", lambda path, payload, timeout: answer)
    with capture_logs() as logs, unavailable():
        swap()
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["streamers_rank"]


def test_no_swap_from_the_service_is_no_swap(service):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(swap=None))
    assert swap() is None


def test_an_open_seat_takes_a_pickup_alone(service):
    state = board([p for p in full_board().players if p.player_id != 13])
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(
        swap={"pickup": 901, "drop": None, "drop_value": None, "drop_basis": None}))
    got = swap(state)
    assert got == das.TransactionSuggestion(got.pickup, None) and got.pickup.player_id == 901


@pytest.mark.parametrize("found", [
    {"pickup": 903, "drop": 12, "drop_value": 18.0, "drop_basis": "season"},       # on waivers
    {"pickup": 999, "drop": 12, "drop_value": 18.0, "drop_basis": "season"},       # not in the pool
    {"pickup": 901, "drop": 2, "drop_value": 30.0, "drop_basis": "season"},        # plays tonight: no candidate
    {"pickup": 901, "drop": None, "drop_value": None, "drop_basis": None},         # no drop on a full roster
    {"pickup": 901, "drop": 12, "drop_value": 18.0, "drop_basis": "vibes"},
    {"pickup": 901, "drop": 12, "drop_value": 18.0, "drop_basis": "projection"},   # retired in step 7e
    {"pickup": 901, "drop": 12, "drop_value": None, "drop_basis": "season"},
])
def test_a_swap_that_can_t_be_used_is_an_error(service, found):
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(swap=found))
    with capture_logs() as logs, unavailable():
        swap()
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["streamers_rank"]


def test_a_pickup_already_on_the_roster_is_an_error(service):
    streamers = [*pool(), fa(12, 120, [1], 50.0)]       # ESPN still lists a rostered player as available
    found = {"pickup": 12, "drop": 13, "drop_value": 21.0, "drop_basis": "season"}
    service.setattr(oc, "post", lambda path, payload, timeout: rust_answer(
        players=[*RUST_LIST, rust_row(12, score=50.0)], swap=found))
    with capture_logs() as logs, unavailable():
        swap(streamers=streamers)
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["streamers_rank"]


def test_without_the_service_the_swap_is_an_error(service):
    service.setattr(settings, "features_token", None)
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        swap()


def test_an_empty_pool_has_no_swap_and_asks_nothing(service):
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    assert swap(streamers=[]) is None


def test_a_category_league_s_swap_is_asked_with_its_categories(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    sent = {}
    service.setattr(fc, "answer", keeping(sent, rust_answer(swap=None)))
    swap(value_kind="cat_value")
    assert sent["body"]["categories"] == CATS["categories"] and sent["body"]["swap"] is not None


def test_a_pool_valued_under_another_scoring_is_an_error(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        swap()


def test_a_scoring_read_that_fails_is_an_error_for_the_swap(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: 1 / 0)
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    with unavailable():
        swap()


# ---- a board's season prices -------------------------------------------------------------------


def season(nba_ids, **kw):
    return run(stream_rank.season_prices(SimpleNamespace(), nba_ids, **kw))


def test_a_board_s_season_goes_as_the_service_takes_it(service):
    sent = {}

    def answer(kind, body, context, check=None, on_failure=None):
        sent.update(kind=kind, body=body, context=context)
        found = {"players": [{"nba_id": 202, "per_game": None}, {"nba_id": 1641705, "per_game": 31.25}],
                 "priced": 1, "engine": ENGINE, "ms": 0.1}
        check(found)
        return found

    service.setattr(fc, "answer", answer)
    # two ESPN ids on one NBA player (a stale id ESPN still lists) both read his price
    got = season({1: 1641705, 2: 202, 7: 1641705}, context={"team_id": 23})
    assert got == {1: 31.25, 7: 31.25}
    assert sent["kind"] == "players_season" and sent["context"] == {"players": 2, "team_id": 23}
    assert sent["body"] == {"today": "2026-12-15", "weights": {"pts": 1.0, "reb": 1.2}, "players": [202, 1641705]}


@pytest.mark.parametrize("failure", [
    _status(400),
    httpx.ReadTimeout("slow"),
    {"players": [{"nba_id": 1641705, "per_game": 31.25}], "priced": 1, "engine": ENGINE},   # one missing
    {"players": [{"nba_id": 1641705, "per_game": 31.25}, {"nba_id": 202, "per_game": None}],     # out of order
     "priced": 1, "engine": ENGINE},
    {"players": [{"nba_id": 202, "per_game": "31"}, {"nba_id": 1641705, "per_game": 1.0}], "priced": 2,
     "engine": ENGINE},
    {"players": [{"nba_id": 202, "per_game": None}, {"nba_id": 1641705, "per_game": None}], "priced": 0,
     "engine": None},                                                     # no engine state
])
def test_a_season_that_can_t_be_used_is_an_error(service, failure):
    def post(path, payload, timeout):
        assert path == "/v1/players/season"
        if isinstance(failure, Exception):
            raise failure
        return failure

    service.setattr(oc, "post", post)
    with capture_logs() as logs, unavailable():
        season({1: 1641705, 2: 202})
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["players_season"]


def test_a_board_with_no_nba_ids_asks_nothing(service):
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    assert season({}) == {}


def test_a_category_board_s_season_is_its_category_value(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    sent = {}
    service.setattr(fc, "answer", keeping(sent, {"players": [{"nba_id": 1641705, "per_game": 1.2}], "priced": 1,
                                                 "engine": ENGINE}))
    season({1: 1641705})
    assert sent["body"] == {"today": "2026-12-15", **CATS, "players": [1641705]}


# ---- players' prices on days (the lanes' nights, Dime's roster; step 7d) ------------------------


def prices(nba_ids, **kw):
    return run(stream_rank.player_prices(SimpleNamespace(), nba_ids, **kw))


def test_players_are_priced_on_the_days_asked_within_the_reach(service):
    sent = {}

    def answer(kind, body, context, check=None, on_failure=None):
        sent.update(kind=kind, body=body, context=context)
        found = {"players": [{"nba_id": 202, "per_game": None},
                             {"nba_id": 1641705, "per_game": 31.25, "nights": [None, 33.1]}],
                 "priced": 1, "engine": ENGINE}
        check(found)
        return found

    service.setattr(fc, "answer", answer)
    yesterday, today, tomorrow = TODAY - timedelta(days=1), TODAY, TODAY + timedelta(days=1)
    past_reach = TODAY + timedelta(days=stream_rank.REACH_DAYS + 1)
    got = prices([1641705, 202, None, 1641705], days=[tomorrow, yesterday, past_reach, today],
                 context={"caller": "stream_lanes"})
    # only the days the service can price are asked, in order; the answer comes back on the days given
    assert sent["body"] == {"today": "2026-12-15", "weights": {"pts": 1.0, "reb": 1.2}, "players": [202, 1641705],
                            "days": [today.isoformat(), tomorrow.isoformat()]}
    assert sent["context"] == {"players": 2, "days": 2, "caller": "stream_lanes"}
    assert got == {1641705: stream_rank.PlayerPrices(31.25, (33.1, None, None, None))}
    assert got[1641705].on(0) == 33.1 and got[1641705].on(3) is None and got[1641705].on(9) is None


def test_nights_on_other_days_than_the_ones_asked_are_an_error(service):
    def post(path, payload, timeout):
        return {"players": [{"nba_id": 1641705, "per_game": 31.25, "nights": [1.0]}], "priced": 1, "engine": ENGINE}

    service.setattr(oc, "post", post)
    with capture_logs() as logs, unavailable():
        prices([1641705], days=[TODAY, TODAY + timedelta(days=1)])
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["players_season"]


def test_a_player_priced_without_nights_when_days_were_asked_is_an_error(service):
    """A service from before step 7d ignores `days`: its season prices alone would leave the lanes
    with no nights at all. Every player the service prices has nights when days are asked."""
    rows = {"players": [{"nba_id": 1641705, "per_game": 31.25, "nights": [44.5]},
                        {"nba_id": 1642000, "per_game": 12.0}], "priced": 2, "engine": ENGINE}
    service.setattr(oc, "post", lambda path, payload, timeout: rows)
    with capture_logs() as logs, unavailable():
        prices([1641705, 1642000], days=[TODAY])
    assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["players_season"]
    # one the service doesn't price has no nights: fine
    rows["players"][1]["per_game"] = None
    found = prices([1641705, 1642000], days=[TODAY])
    assert found[1641705].on(0) == 44.5 and 1642000 not in found


def test_a_points_only_read_asks_nothing_in_a_category_league(service):
    service.setattr(fc, "board_scoring", lambda info, team_id=None: CATS)
    service.setattr(fc, "answer", lambda *a, **k: pytest.fail("asked"))
    assert prices([1641705], days=[TODAY], points_only=True) == {}
