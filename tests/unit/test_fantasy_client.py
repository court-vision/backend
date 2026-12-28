"""
services.fantasy_client: the league projection, values, the move tester and the trade finder
answered by the features service, priced by the pricing engine there (Python's own answers went in
Rust plan step 7c).

The league goes as one request: players by NBA id with the NBA's team codes, a player the stored
snapshot doesn't carry with our stored value, the league's weights kept to the engine's stats. The
service's answer carries the desk's fields and the engine state it priced from (`projection_as_of`);
a move it refuses is a 400 with the league's code; a call that fails, or an answer that isn't the
contract's (`typestry.features`), is a log line, a dashboard row and PRICING_UNAVAILABLE (503).
"""

import asyncio
import json
from collections import deque
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
from metrics_client import recording
from pydantic import SecretStr
from structlog.testing import capture_logs
from typestry import features

from cv_core.errors import BadRequestError
from cv_core.errors import ServiceUnavailableError
from core.settings import settings
from schemas.league_moves import LeagueMoveTestData
from schemas.league_values import LeagueValuesData
from services import fantasy_client as fc
from services import league_moves as lm
from services import league_moves_service as lms
from services import league_projection as lp
from services import league_projection_service as lps
from services import league_values_service as lvs
from services import optimizer_client as oc
from services import optimizer_shadows
from tests.features_standin import heard, stand_in, whole

pytestmark = pytest.mark.unit

MON = date(2026, 11, 23)
ENGINE = {"version": 1765267200000, "as_of": "2026-11-23", "built_at": "2026-11-23T10:00:21",
          "stored_run": "abc"}


@pytest.fixture
def service(monkeypatch):
    """The service set up (its address and token), an empty dashboard queue, and the league's
    weights read without a database."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(fc, "league_weights", lambda info: {"pts": 1.0, "reb": 1.2})
    return monkeypatch


def rows():
    return optimizer_shadows._take(100)


def proj(name, team, *, nba=None, espn=None, projected=True, unplayed=False, slot=None, slots=("PG", "UT")):
    return lp.ProjPlayer(name=name, team=team, slots=frozenset(slots), player_id=nba, projected=projected,
                         slot=slot, unplayed=unplayed, espn_id=espn)


WEEKS = [lp.DatedWeek(number=n, start=MON + timedelta(days=7 * (n - 1)), days=tuple(frozenset() for _ in range(7)))
         for n in (1, 2)]


def small_league(today_left=None):
    wemby = proj("Victor Wembanyama", "SA", nba=1641705, espn=5104157, slot="UT")
    out = proj("Out Guy", "NO", nba=None, espn=77, projected=False, slot="BE")
    rookie = proj("Rookie", "GS", nba=9, espn=78, projected=False, unplayed=True, slot="IR")
    return lp.League(
        rosters=(lp.Roster(1, "Atlas", (wemby, out, rookie)),),
        standings=(lp.Standing(league_team_id=1, team_name="Atlas", rank=1, wins=3, losses=1, ties=0,
                               points_for=4100.5, points_against=None),),
        schedule=(lp.Pairing(matchup=1, home=1, away=None, home_score=120.5, away_score=None, winner=None),),
        periods={1: (1,), 2: (2,)}, current_matchup=1, regular_season_matchups=2, playoff_teams=0,
        roster_slots={"UT": 1, "BE": 1, "IR": 1}, mine=1, reseed=False, today_left=today_left,
    )


def test_the_request_names_each_player_as_the_engine_knows_him():
    free = proj("Free", "PHO", nba=5, espn=99)
    req = fc.league_request(small_league({"SA": 0.5, "SAS": 0.25, "NO": 1.0}), WEEKS, MON, {"pts": 1.0}, seed=42,
                            runs=500, free_agents=[free])
    heard(features.LEAGUE_PROJECTION, req)
    assert (req["today"], req["seed"], req["runs"], req["weights"]) == ("2026-11-23", 42, 500, {"pts": 1.0})
    assert req["weeks"] == [{"number": 1, "start": "2026-11-23", "days": 7},
                            {"number": 2, "start": "2026-11-30", "days": 7}]
    assert req["periods"] == {"1": [1], "2": [2]}
    # ESPN's team codes as the NBA's (the engine's schedule), tonight's games by the same codes
    assert req["today_left"] == {"SAS": 0.25, "NOP": 1.0}
    wemby, out, rookie = req["rosters"][0]["players"]
    assert wemby == {"name": "Victor Wembanyama", "espn_id": 5104157, "player_id": 1641705, "team": "SAS",
                     "slots": ["PG", "UT"], "slot": "UT"}            # the engine prices him
    # one the engine doesn't price plays no games: no stored figure goes with him (Rust plan step 7e)
    assert (out["team"], rookie["team"]) == ("NOP", "GSW")
    assert not any("fallback" in p for p in (wemby, out, rookie, req["free_agents"][0]))
    assert req["free_agents"][0]["team"] == "PHX"
    assert req["standings"][0]["points_against"] == 0.0
    assert req["schedule"][0] == {"matchup": 1, "home": 1, "away": None, "home_score": 120.5, "away_score": None,
                                  "winner": None}
    assert fc.league_request(small_league(), WEEKS, MON, {})["today_left"] is None


def test_the_league_s_weights_keep_the_stats_the_engine_s_line_carries(monkeypatch):
    from services.player_value_service import PlayerValueService

    scoring = SimpleNamespace(points=SimpleNamespace(weights={"pts": 1.0, "oreb": 0.5, "min": 0.1, "dd": 5.0,
                                                              "tov": -1.0}))
    seen = {}

    def scoring_for(info):
        seen["preview"] = info.scoring_preview
        return scoring

    monkeypatch.setattr(PlayerValueService, "scoring_for", staticmethod(scoring_for))
    info = SimpleNamespace(model_copy=lambda update: SimpleNamespace(scoring_preview=update["scoring_preview"]))
    # a double-double bonus is priced as the line's chance of one (step 7b); offensive rebounds aren't priced
    assert fc.league_weights(info) == {"pts": 1.0, "min": 0.1, "dd": 5.0, "tov": -1.0}
    assert seen["preview"] is None                   # the league's own points, never the display preview


def test_a_category_scoring_goes_as_its_categories():
    from services.scoring.resolver import resolve_scoring

    body = fc.scoring_body(resolve_scoring(None, preview="categories"))
    assert body["weights"] == {} and [c["key"] for c in body["categories"]] == [
        "fg_pct", "ft_pct", "fg3m", "pts", "reb", "ast", "stl", "blk", "tov"]
    assert body["categories"][0] == {"key": "fg_pct", "higher_is_better": True, "numerator": "fgm",
                                     "denominator": "fga"}
    assert body["categories"][-1] == {"key": "tov", "higher_is_better": False, "numerator": None,
                                      "denominator": None}
    assert fc.scoring_body(resolve_scoring(None)) == {"weights": fc.points_weights(resolve_scoring(None))}


def test_the_service_s_answer_is_the_answer(service):
    asked = stand_in(service, {features.LEAGUE_PROJECTION: lambda body: whole(
        features.LeagueProjection, {"engine": ENGINE, "ms": 31.5})})
    league = whole(features.LeagueRequest, {"rosters": [{"league_team_id": 1}, {"league_team_id": 2}]})
    with capture_logs() as logs:
        answer = fc.answer(features.LEAGUE_PROJECTION, league, {"league_id": 7})
    assert answer["engine"] == ENGINE and asked == [(features.LEAGUE_PROJECTION, league)]
    [line] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert (line["endpoint"], line["teams"], line["service_ms"], line["engine_as_of"], line["league_id"]) == \
        ("league_projection", 2, 31.5, "2026-11-23", 7)
    assert rows() == []


VALUES = whole(features.LeagueValues, {"engine": ENGINE})


def _status(code, body):
    request = httpx.Request("POST", "http://features.test:8080/v1/league/move")
    response = httpx.Response(code, json=body, request=request)
    return httpx.HTTPStatusError(f"{code}", request=request, response=response)


def test_a_move_the_league_can_t_take_is_refused_with_the_league_s_code(service):
    def post(route, body, timeout):
        raise _status(422, {"code": "LEAGUE_MOVE_NOT_YOURS", "error": "You don't have that player"})

    service.setattr(oc, "post", post)
    with recording() as points, pytest.raises(BadRequestError) as refused:
        fc.answer(features.LEAGUE_MOVE, whole(features.MoveRequest))
    assert [(p["subject"], p["outcome"]) for p in points] == [("league_move", "ok")]     # a no is an answer
    assert refused.value.error_code == "LEAGUE_MOVE_NOT_YOURS"
    assert rows() == []


@pytest.mark.parametrize("failure, error", [
    (_status(503, {"error": "the engine has no state: no state built yet", "code": None}), "HTTPStatusError"),
    (_status(400, {"error": "no stat named fpts", "code": "LEAGUE_BAD_REQUEST"}), "HTTPStatusError"),
    (httpx.ConnectError("refused"), "ConnectError"),
    ({}, "ValidationError"),                                         # not a league's values
    ({**VALUES, "engine": None}, "ValidationError"),                 # no engine state named
    ({**VALUES, "engine": {**ENGINE, "as_of": None}}, "ValidationError"),   # no morning
    ({**VALUES, "engine": {**ENGINE, "as_of": "yesterday"}}, "ValueError"),  # not a date
    (_status(422, None), "HTTPStatusError"),                         # a refusal that isn't one
    (_status(422, ["LEAGUE_MOVE_NOT_YOURS"]), "HTTPStatusError"),
])
def test_a_question_the_service_can_t_answer_is_an_error(service, failure, error):
    def post(route, body, timeout):
        if isinstance(failure, Exception):
            raise failure
        return route.read(json.dumps(failure))

    service.setattr(oc, "post", post)
    with capture_logs() as logs, recording() as points, pytest.raises(ServiceUnavailableError) as raised:
        fc.answer(features.LEAGUE_VALUES, whole(features.ValuesRequest), {"league_id": 7})
    why = f"answered {failure.response.status_code}" if isinstance(failure, httpx.HTTPStatusError) else error
    assert [(p["outcome"], p["why"], p["detail"]) for p in points] == [("failed", why, {"league_id": 7})]
    assert raised.value.error_code == "PRICING_UNAVAILABLE" and raised.value.status_code == 503
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["league_id"]) == ("league_values", error, 7)
    [row] = rows()
    assert (row["endpoint"], row["outcome"]) == ("league_values", "failed")


@pytest.mark.parametrize("route, seconds", [
    (features.DRAFT_BOARD, 5.0), (features.DRAFT_RECAP, 5.0), (features.DRAFT_MOCK, 3.0),
    (features.STATS_CATEGORIES, 2.0), (features.MATCHUP_WHATIF, 2.0), (features.LEAGUE_LINE, 20.0),
    (features.LEAGUE_MOVE, 10.0),                                    # one with no time of its own
], ids=lambda v: getattr(v, "name", None))
def test_a_route_is_waited_on_as_long_as_its_readers_can(service, route, seconds):
    waited = []

    def post(route, body, timeout):
        waited.append(timeout)
        raise httpx.ReadTimeout("slow")

    service.setattr(oc, "post", post)
    with pytest.raises(ServiceUnavailableError):
        fc.answer(route, whole(route.takes))
    [timeout] = waited
    assert (timeout.read, timeout.connect) == (seconds, 0.5)


def test_without_the_service_nothing_is_asked_and_it_is_an_error(monkeypatch):
    monkeypatch.setattr(settings, "features_token", None)
    monkeypatch.setattr(oc, "post", lambda *a: pytest.fail("asked"))
    with pytest.raises(ServiceUnavailableError):
        fc.answer(features.LEAGUE_PROJECTION, whole(features.LeagueRequest))


@pytest.mark.parametrize("route", [features.PLAYERS_SEASON, features.MATCHUP_WHATIF])
def test_an_answer_that_is_nothing_but_prices_needs_the_engine(service, route):
    """The contract lets these two answer without engine state; there is nothing in one the backend
    can use, so it is a failed call. The day's plan, say, still orders by the board's own values."""
    without = {r: (lambda body, r=r: whole(r.answers)) for r in (route, features.DAY_PLAN)}
    stand_in(service, without)
    with pytest.raises(ServiceUnavailableError):
        fc.answer(route, whole(route.takes))
    assert fc.answer(features.DAY_PLAN, whole(features.DayRequest))["engine"] is None


# ------------------------------- the services ------------------------------- #


def test_the_projection_reads_the_engine_s_morning(service):
    from tests.unit.test_league_moves import _league_info

    read = lps.LeagueRead(payload={"settings": {"name": "Test League"}}, league=small_league(), weeks=list(WEEKS),
                          snapshot=None, entries=[], seed=7, today=MON, tiebreaker=None, divisions=1)
    async def read_points(info, league_now=None):
        return read.payload

    async def read_league(info, today, payload=None):
        return read

    service.setattr(lps, "read_points_league", read_points)
    service.setattr(lps, "read_league", read_league)
    service.setattr(lps, "run_db", _direct)
    asked = stand_in(service, {features.LEAGUE_PROJECTION: lambda body: whole(
        features.LeagueProjection, {"current_matchup": 1, "simulations": 10000, "engine": ENGINE, "ms": 30.0})})
    out = asyncio.run(lps.league_projection(_league_info(), today=MON))
    [(route, body)] = asked
    assert route is features.LEAGUE_PROJECTION and body["seed"] == 7
    assert body["weights"] == {"pts": 1.0, "reb": 1.2}
    assert out["projection_as_of"] == "2026-11-23" and "engine" not in out and "ms" not in out
    assert not any(n.startswith("No live projection") for n in out["notes"])


async def _direct(name, fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _price_rows(body):
    """The service's league values for `body`: each player at 10 a game, ranked in the request's
    order."""
    rank = iter(range(1, 1000))

    def row(started):
        n = next(rank)
        return {"per_game": 10.0, "team_games": 4, "games": 4.0, "value": 40.0, "season_games": 20.0,
                "season_value": 200.0, "started": started, "window_rank": n, "season_rank": n,
                "projected": True, "unplayed": False, "team": "ATL"}

    window = body["window"]
    return whole(features.LeagueValues, {
        "rostered": [[row(40.0) for _ in r["players"]] for r in body["league"]["rosters"]],
        "free_agents": [row(None) for _ in body["league"]["free_agents"]], "final_matchup": 8, "starters": 10,
        "window": {"key": window["key"], "first_matchup": window["first"], "last_matchup": window["last"],
                   "weeks": [6, 7, 8], "days": 18},
        "engine": ENGINE, "ms": 12.0})


def test_the_values_read_back_from_the_service(service):
    from tests.unit.test_league_values import _fa, _fake_reads, _league_info

    _fake_reads(service, [_fa(901, "Streamer", "BOS", 18.0), _fa(902, "Deep", "CHI", 2.0, "waivers")])
    asked = stand_in(service, {features.LEAGUE_VALUES: _price_rows})
    rust = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    LeagueValuesData.model_validate(rust)
    assert asked[0][1]["window"] == {"key": "next_4", "first": 6, "last": 8}
    assert rust["projection_as_of"] == "2026-11-23"
    assert all(p["projected"] and p["nba_team"] == "ATL" for p in rust["players"])   # as the engine has them
    assert [p["window_rank"] for p in rust["players"]] == sorted(p["window_rank"] for p in rust["players"])
    assert (rust["window"]["first_matchup"], rust["window"]["last_matchup"]) == (6, 8)

    # an answer about another league is an error: the prices name nobody, so the counts tell
    stand_in(service, {features.LEAGUE_VALUES: lambda body: {**_price_rows(body), "rostered": []}})
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    [row] = rows()
    assert (row["endpoint"], row["error"]) == ("league_values", "ValueError")


def test_a_move_is_tested_on_the_engine_s_prices_or_refused_with_its_code(service):
    from tests.unit.test_league_moves import FAS, _league_info, _patch, fit_league, refused, tested

    move = lm.Move(give=(12, 13), get=(21,), partner=2)
    asked = _patch(service, fit_league(), FAS, answer=tested)
    rust = asyncio.run(lms.move_test(_league_info(), move, today=MON, runs=500))
    LeagueMoveTestData.model_validate(rust)
    [(_route, body)] = asked
    assert body["move"] == {"give": [12, 13], "get": [21], "add": [], "drop": [], "partner": 2}
    assert body["league"]["seed"] == 7 and body["league"]["runs"] == 500
    assert rust["projection_as_of"] == "2026-11-23" and "engine" not in rust and "ms" not in rust
    assert any("drops Centre Three" in n for n in rust["notes"])

    _patch(service, fit_league(), FAS, answer=refused("LEAGUE_MOVE_NOT_THEIRS", "Bricks doesn't have that player"))
    with pytest.raises(BadRequestError) as raised:
        asyncio.run(lms.move_test(_league_info(), lm.Move(give=(12,), get=(99,), partner=2), today=MON))
    assert raised.value.error_code == "LEAGUE_MOVE_NOT_THEIRS"


# ------------------------------- step 2b: trades ------------------------------- #


FILL = {"add": {"name": "Fill", "espn_id": 95}, "drop": {"name": "Spare", "espn_id": 55}, "gain": 189.0,
        "gain_week": 63.0}


def test_trades_are_found_on_the_engine_s_prices_or_the_search_is_an_error(service):
    from schemas.league_moves import LeagueTradesData
    from tests.unit.test_league_moves import FAS, _league_info, _patch, fit_league, searched

    found = searched({}, moves=[FILL])
    asked = _patch(service, fit_league(), FAS, protected=frozenset({11}), answer=lambda body: found)
    rust = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    LeagueTradesData.model_validate(rust)
    [(route, body)] = asked
    assert route is features.LEAGUE_TRADES
    assert body["window"] == {"first": rust["window"]["first_matchup"], "last": rust["window"]["last_matchup"]}
    assert body["search"] == {"protected": [11], "partner": None, "valued": lms.TRADES_VALUED}
    assert [r["league_team_id"] for r in body["league"]["rosters"]] == [r.league_team_id for r in fit_league().rosters]
    assert len(body["league"]["free_agents"]) == len(FAS)
    assert rust["projection_as_of"] == "2026-11-23" and rust["trades"] == found["trades"]

    # an answer that isn't the contract's: logged, and the search is an error. A trade or a move
    # the response can't carry, or a field gone, is one
    no_gain = {k: v for k, v in found["free_agent_moves"][0].items() if k != "gain_week"}
    no_start = {k: v for k, v in found.items() if k != "start"}
    for field, answer in (("tried", {**found, "tried": "many"}), ("trades", {**found, "trades": [{}]}),
                          ("partner_free_agent_moves", {**found, "partner_free_agent_moves": [{"add": {"name": "X"}}]}),
                          ("free_agent_moves", {**found, "free_agent_moves": [no_gain]}), ("start", no_start)):
        service.setattr(oc, "post", lambda route, body, timeout, answer=answer: route.read(json.dumps(answer)))
        with capture_logs() as logs, pytest.raises(ServiceUnavailableError):
            asyncio.run(lms.find_trades(7, _league_info(), today=MON))
        [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
        assert failed["endpoint"] == "league_trades" and field in failed["detail"]
