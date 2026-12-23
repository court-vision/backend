"""
services.fantasy_client: the league projection, values, the move tester and the trade finder
answered by the features service, priced by the pricing engine there (Python's own answers went in
Rust plan step 7c).

The league goes as one request: players by NBA id with the NBA's team codes, a player the stored
snapshot doesn't carry with our stored value, the league's weights kept to the engine's stats. The
service's answer carries the desk's fields and the engine state it priced from (`projection_as_of`);
a move it refuses is a 400 with the league's code; a call that fails or an answer that doesn't read
back is a log line, a dashboard row and PRICING_UNAVAILABLE (503).
"""

import asyncio
from collections import deque
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.errors import BadRequestError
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
from services.live_projection import Run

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


def proj(name, team, value, *, nba=None, espn=None, projected=True, chance=1.0, unplayed=False, slot=None,
         slots=("PG", "UT")):
    timeline = (Run(first=MON, last=MON + timedelta(days=30), games=12, chance=0.9),) if projected else ()
    return lp.ProjPlayer(name=name, team=team, value=value, slots=frozenset(slots), timeline=timeline,
                         chance=chance, player_id=nba, projected=projected, slot=slot, unplayed=unplayed,
                         espn_id=espn)


WEEKS = [lp.DatedWeek(number=n, start=MON + timedelta(days=7 * (n - 1)), days=tuple(frozenset() for _ in range(7)))
         for n in (1, 2)]


def small_league(today_left=None):
    wemby = proj("Victor Wembanyama", "SA", 52.0, nba=1641705, espn=5104157, slot="UT")
    out = proj("Out Guy", "NO", 20.0, nba=None, espn=77, projected=False, chance=0.0, slot="BE")
    rookie = proj("Rookie", "GS", 15.0, nba=9, espn=78, projected=False, chance=0.0, unplayed=True, slot="IR")
    return lp.League(
        rosters=(lp.Roster(1, "Atlas", (wemby, out, rookie)),),
        standings=(lp.Standing(league_team_id=1, team_name="Atlas", rank=1, wins=3, losses=1, ties=0,
                               points_for=4100.5, points_against=None),),
        schedule=(lp.Pairing(matchup=1, home=1, away=None, home_score=120.5, away_score=None, winner=None),),
        periods={1: (1,), 2: (2,)}, current_matchup=1, regular_season_matchups=2, playoff_teams=0,
        roster_slots={"UT": 1, "BE": 1, "IR": 1}, mine=1, reseed=False, today_left=today_left,
    )


def test_the_request_names_each_player_as_the_engine_knows_him():
    free = proj("Free", "PHO", 11.0, nba=5, espn=99)
    req = fc.league_request(small_league({"SA": 0.5, "SAS": 0.25, "NO": 1.0}), WEEKS, MON, {"pts": 1.0}, seed=42,
                            runs=500, free_agents=[free])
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
    sent = {}

    def post(path, payload, timeout):
        sent.update(path=path, payload=payload)
        return {"teams": [], "engine": ENGINE, "ms": 31.5}

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        answer = fc.answer("league_projection", {"rosters": [{}, {}]}, {"league_id": 7})
    assert answer["engine"] == ENGINE and sent["path"] == "/v1/league/projection"
    [line] = [e for e in logs if e["event"] == "optimizer_answered"]
    assert (line["endpoint"], line["teams"], line["service_ms"], line["engine_as_of"], line["league_id"]) == \
        ("league_projection", 2, 31.5, "2026-11-23", 7)
    assert rows() == []


def _status(code, body):
    request = httpx.Request("POST", "http://features.test:8080/v1/league/move")
    response = httpx.Response(code, json=body, request=request)
    return httpx.HTTPStatusError(f"{code}", request=request, response=response)


def test_a_move_the_league_can_t_take_is_refused_with_the_league_s_code(service):
    def post(path, payload, timeout):
        raise _status(422, {"code": "LEAGUE_MOVE_NOT_YOURS", "error": "You don't have that player"})

    service.setattr(oc, "post", post)
    with pytest.raises(BadRequestError) as refused:
        fc.answer("league_move", {"league": {}, "move": {}})
    assert refused.value.error_code == "LEAGUE_MOVE_NOT_YOURS"
    assert rows() == []


@pytest.mark.parametrize("failure, error", [
    (_status(503, {"error": "the engine has no state: no state built yet", "code": None}), "HTTPStatusError"),
    (_status(400, {"error": "no stat named fpts", "code": "LEAGUE_BAD_REQUEST"}), "HTTPStatusError"),
    (httpx.ConnectError("refused"), "ConnectError"),
    ({"teams": []}, "ValueError"),                                   # no engine state named
    ({"teams": [], "engine": {}}, "ValueError"),                     # no morning
    ({"teams": [], "engine": {"as_of": "yesterday"}}, "ValueError"),  # not a date
    (_status(422, None), "HTTPStatusError"),                         # a refusal that isn't one
    (_status(422, ["LEAGUE_MOVE_NOT_YOURS"]), "HTTPStatusError"),
])
def test_a_question_the_service_can_t_answer_is_an_error(service, failure, error):
    def post(path, payload, timeout):
        if isinstance(failure, Exception):
            raise failure
        return failure

    service.setattr(oc, "post", post)
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError) as raised:
        fc.answer("league_values", {"league": {}}, {"league_id": 7})
    assert raised.value.error_code == "PRICING_UNAVAILABLE" and raised.value.status_code == 503
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["league_id"]) == ("league_values", error, 7)
    [row] = rows()
    assert (row["endpoint"], row["outcome"]) == ("league_values", "failed")


def test_without_the_service_nothing_is_asked_and_it_is_an_error(monkeypatch):
    monkeypatch.setattr(settings, "features_token", None)
    monkeypatch.setattr(oc, "post", lambda *a: pytest.fail("asked"))
    with pytest.raises(ServiceUnavailableError):
        fc.answer("league_projection", {})


# ------------------------------- the services ------------------------------- #


def test_the_projection_reads_the_engine_s_morning(service):
    from tests.unit.test_league_moves import _league_info

    read = lps.LeagueRead(payload={"settings": {"name": "Test League"}}, league=small_league(), weeks=list(WEEKS),
                          snapshot=None, entries=[], seed=7, today=MON, tiebreaker=None, divisions=1)
    answered = {"current_matchup": 1, "simulations": 10000, "incomplete_weeks": [], "matchups": [], "teams": [],
                "in_playoffs": False}
    asked = {}

    async def read_points(info):
        return read.payload

    async def read_league(info, today, payload=None):
        return read

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def answer(kind, body, context, check=None):
        asked.update(kind=kind, body=body)
        return {**answered, "engine": ENGINE, "ms": 30.0}

    service.setattr(lps, "read_points_league", read_points)
    service.setattr(lps, "read_league", read_league)
    service.setattr(lps, "run_db", direct)
    service.setattr(fc, "answer", answer)
    out = asyncio.run(lps.league_projection(_league_info(), today=MON))
    assert asked["kind"] == "league_projection" and asked["body"]["seed"] == 7
    assert asked["body"]["weights"] == {"pts": 1.0, "reb": 1.2}
    assert out["projection_as_of"] == "2026-11-23" and "engine" not in out and "ms" not in out
    assert not any(n.startswith("No live projection") for n in out["notes"])


async def _direct(name, fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _price_rows(body):
    """The service's league values for `body` (each player at 10 a game, ranked in the request's
    order), as `league_values_service.from_rust` reads them."""
    rank = iter(range(1, 1000))

    def row(started):
        n = next(rank)
        return {"per_game": 10.0, "team_games": 4, "games": 4.0, "value": 40.0, "season_games": 20.0,
                "season_value": 200.0, "started": started, "window_rank": n, "season_rank": n,
                "projected": True, "unplayed": False, "team": "ATL"}

    window = body["window"]
    return {"rostered": [[row(40.0) for _ in r["players"]] for r in body["league"]["rosters"]],
            "free_agents": [row(None) for _ in body["league"]["free_agents"]], "final_matchup": 8,
            "season_end": "2027-04-11", "starters": 10, "tiers": [], "edge": None, "tracks": [],
            "window": {"key": window["key"], "first_matchup": window["first"], "last_matchup": window["last"],
                       "weeks": [6, 7, 8], "days": 18, "incomplete_weeks": []},
            "engine": ENGINE, "ms": 12.0}


def test_the_values_read_back_from_the_service(service):
    from tests.unit.test_league_values import _fa, _fake_reads, _league_info

    listed = [_fa(901, "Streamer", "BOS", 18.0), _fa(902, "Deep", "CHI", 2.0, "waivers")]
    real = lps.rust_answer
    _fake_reads(service, listed)
    service.setattr(lps, "rust_answer", real)
    service.setattr(lps, "run_db", _direct)

    def answer(kind, body, context, check=None):
        assert kind == "league_values" and body["window"] == {"key": "next_4", "first": 6, "last": 8}
        return _price_rows(body)

    service.setattr(fc, "answer", answer)
    rust = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    LeagueValuesData.model_validate(rust)
    assert rust["projection_as_of"] == "2026-11-23"
    assert all(p["projected"] and p["nba_team"] == "ATL" for p in rust["players"])   # as the engine has them
    assert [p["window_rank"] for p in rust["players"]] == sorted(p["window_rank"] for p in rust["players"])
    assert (rust["window"]["first_matchup"], rust["window"]["last_matchup"]) == (6, 8)

    # an answer that doesn't read back is an error
    service.setattr(fc, "answer", lambda kind, body, context, check=None: {"engine": ENGINE, "rostered": [],
                                                                             "free_agents": []})
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    [row] = rows()
    assert (row["endpoint"], row["error"]) == ("league_values", "ValueError")

    # so is one whose prices aren't numbers (a null rank would only fail later, in the sort)
    def null_rank(kind, body, context, check=None):
        good = answer(kind, body, context)
        good["free_agents"][0]["window_rank"] = None
        return good

    service.setattr(fc, "answer", null_rank)
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError):
        asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert failed["detail"] == "the service's window_rank is None"


def test_a_move_is_tested_on_the_engine_s_prices_or_refused_with_its_code(service):
    from tests.unit.test_league_moves import FAS, _league_info, _patch, fit_league, tested

    real = lps.rust_answer
    _patch(service, fit_league(), FAS)
    service.setattr(lps, "rust_answer", real)
    service.setattr(lps, "run_db", _direct)
    move = lm.Move(give=(12, 13), get=(21,), partner=2)

    def answer(kind, body, context, check=None):
        assert kind == "league_move" and body["move"] == {"give": [12, 13], "get": [21], "add": [], "drop": [],
                                                          "partner": 2}
        assert body["league"]["seed"] == 7 and body["league"]["runs"] == 500
        return {**tested(kind, body), "engine": ENGINE}

    service.setattr(fc, "answer", answer)
    rust = asyncio.run(lms.move_test(_league_info(), move, today=MON, runs=500))
    LeagueMoveTestData.model_validate(rust)
    assert rust["projection_as_of"] == "2026-11-23" and "engine" not in rust and "ms" not in rust
    assert any("drops Centre Three" in n for n in rust["notes"])

    def refuse(kind, body, context, check=None):
        raise BadRequestError("LEAGUE_MOVE_NOT_THEIRS", "Bricks doesn't have that player")

    service.setattr(fc, "answer", refuse)
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(lms.move_test(_league_info(), lm.Move(give=(12,), get=(99,), partner=2), today=MON))
    assert refused.value.error_code == "LEAGUE_MOVE_NOT_THEIRS"


# ------------------------------- step 2b: trades ------------------------------- #


def _post_answers(service, answers):
    """The service's answers by path (an exception is raised for that path); records the bodies."""
    asked = []

    def post(path, body, timeout):
        asked.append((path, body, timeout))
        out = answers[path]
        if isinstance(out, Exception):
            raise out
        return out() if callable(out) else out

    service.setattr(oc, "post", post)
    return asked


FILL = {"add": {"name": "Fill", "espn_id": 95}, "drop": {"name": "Spare", "espn_id": 55}, "gain": 189.0,
        "gain_week": 63.0}


def test_trades_are_found_on_the_engine_s_prices_or_the_search_is_an_error(service):
    from schemas.league_moves import LeagueTradesData
    from tests.unit.test_league_moves import FAS, _league_info, _patch, fit_league, searched

    real = lps.rust_answer
    _patch(service, fit_league(), FAS, protected=frozenset({11}))
    service.setattr(lps, "rust_answer", real)
    service.setattr(lps, "run_db", _direct)
    found = {k: v for k, v in searched("league_trades", {}, moves=[FILL]).items() if k not in ("engine", "ms")}

    asked = _post_answers(service, {fc.PATHS["league_trades"]: {**found, "engine": ENGINE, "ms": 12.0}})
    rust = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    LeagueTradesData.model_validate(rust)
    [(path, body, _timeout)] = asked
    assert path == "/v1/league/trades"
    assert body["window"] == {"first": rust["window"]["first_matchup"], "last": rust["window"]["last_matchup"]}
    assert body["search"] == {"protected": [11], "partner": None, "valued": lms.TRADES_VALUED}
    assert [r["league_team_id"] for r in body["league"]["rosters"]] == [r.league_team_id for r in fit_league().rosters]
    assert len(body["league"]["free_agents"]) == len(FAS)
    assert rust["projection_as_of"] == "2026-11-23" and rust["trades"] == found["trades"]

    # an answer that doesn't read back: logged, and the search is an error
    _post_answers(service, {fc.PATHS["league_trades"]: {**found, "tried": "many", "engine": ENGINE}})
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError):
        asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    failed = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert [e["endpoint"] for e in failed] == ["league_trades"] and "tried" in failed[0]["detail"]

    # a trade or move the response can't carry, or a field find_trades reads gone: the same
    no_gain = {k: v for k, v in FILL.items() if k != "gain_week"}
    no_start = {k: v for k, v in found.items() if k != "start"}
    for answer in ({**found, "trades": [{}]}, {**found, "partner_free_agent_moves": [{"add": {"name": "X"}}]},
                   {**found, "free_agent_moves": [no_gain]}, no_start):
        _post_answers(service, {fc.PATHS["league_trades"]: {**answer, "engine": ENGINE}})
        with capture_logs() as logs, pytest.raises(ServiceUnavailableError):
            asyncio.run(lms.find_trades(7, _league_info(), today=MON))
        assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"] == ["league_trades"]
