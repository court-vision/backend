"""
services.fantasy_client: the league projection, values and the move tester answered by the features
service, priced by the pricing engine there, with Python as the fallback.

The league goes as one request: players by NBA id with the NBA's team codes, a player the stored
snapshot doesn't carry with Python's own value as a fallback, the league's weights kept to the
engine's stats. The service's answer carries Python's fields and the engine state it priced from
(`projection_as_of`); a move it refuses is the same 400 with Python's code; a call that fails is a
log line and a dashboard row, and Python answers.
"""

import asyncio
import dataclasses
from collections import deque
from datetime import date, timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.errors import BadRequestError
from core.settings import settings
from schemas.league_moves import LeagueMoveTestData
from schemas.league_values import LeagueValuesData
from services import fantasy_client as fc
from services import league_moves as lm
from services import league_moves_service as lms
from services import league_projection as lp
from services import league_projection_service as lps
from services import league_values as lv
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
    assert (out["team"], out["fallback"]) == ("NOP", {"value": 20.0, "chance": 0.0, "unplayed": False})
    assert (rookie["team"], rookie["fallback"]) == ("GSW", {"value": 15.0, "chance": 0.0, "unplayed": True})
    assert req["free_agents"][0]["team"] == "PHX" and "fallback" not in req["free_agents"][0]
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


def test_a_move_the_league_can_t_take_is_refused_with_python_s_code(service):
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
def test_a_question_the_service_can_t_answer_goes_to_python(service, failure, error):
    def post(path, payload, timeout):
        if isinstance(failure, Exception):
            raise failure
        return failure

    service.setattr(oc, "post", post)
    with capture_logs() as logs:
        assert fc.answer("league_values", {"league": {}}, {"league_id": 7}) is None
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert (failed["endpoint"], failed["error"], failed["league_id"]) == ("league_values", error, 7)
    [row] = rows()
    assert (row["endpoint"], row["outcome"], row["detail"]["fallback"]) == ("league_values", "failed", "python")


def test_nothing_is_asked_without_the_service(monkeypatch):
    monkeypatch.setattr(settings, "features_token", None)
    monkeypatch.setattr(oc, "post", lambda *a: pytest.fail("asked"))
    assert fc.answer("league_projection", {}) is None
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(fc, "RUST_ANSWERS", frozenset())
    assert fc.answer("league_projection", {}) is None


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
    service.setattr(lps, "run_cpu", lambda *a, **k: pytest.fail("Python projected"))
    service.setattr(fc, "answer", answer)
    out = asyncio.run(lps.league_projection(_league_info(), today=MON))
    assert asked["kind"] == "league_projection" and asked["body"]["seed"] == 7
    assert asked["body"]["weights"] == {"pts": 1.0, "reb": 1.2}
    assert out["projection_as_of"] == "2026-11-23" and "engine" not in out and "ms" not in out
    assert not any(n.startswith("No live projection") for n in out["notes"])


async def _direct(name, fn, *args, **kwargs):
    return fn(*args, **kwargs)


def test_the_values_read_back_as_python_s(service):
    from tests.unit.test_league_values import _fa, _fake_reads, _league_info

    listed = [_fa(901, "Streamer", "BOS", 18.0), _fa(902, "Deep", "CHI", 2.0, "waivers")]
    _fake_reads(service, listed)
    service.setattr(lps, "run_db", _direct)
    priced = {}
    real = lv.price_league

    def price_league(*args):
        priced["result"] = real(*args)
        return priced["result"]

    # Python's own answer first
    service.setattr(fc, "answer", lambda kind, body, context, check=None: None)
    service.setattr(lv, "price_league", price_league)
    python = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))

    # then the service's: the same prices, a list per roster in the request's order, each with what
    # the engine knows of him
    def answer(kind, body, context, check=None):
        assert kind == "league_values" and body["window"] == {"key": "next_4", "first": 6, "last": 8}
        result = priced["result"]

        def row(price):
            return {**dataclasses.asdict(price), "projected": True, "unplayed": False, "team": "ATL"}

        return {**result, "engine": ENGINE, "ms": 12.0,
                "rostered": [[row(x) for x in result["rostered"][r["league_team_id"]]]
                             for r in body["league"]["rosters"]],
                "free_agents": [row(x) for x in result["free_agents"]]}

    service.setattr(fc, "answer", answer)
    service.setattr(lvs, "run_cpu", lambda *a, **k: pytest.fail("Python priced it"))
    rust = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    LeagueValuesData.model_validate(rust)
    assert rust["projection_as_of"] == "2026-11-23" and python["projection_as_of"] is None
    same = ("name", "value", "per_game", "window_rank", "season_rank", "team_games", "games", "season_value",
            "started")
    assert [{k: p[k] for k in same} for p in rust["players"]] == [{k: p[k] for k in same} for p in python["players"]]
    assert all(p["projected"] and p["nba_team"] == "ATL" for p in rust["players"])   # as the engine has them
    assert rust["window"] == python["window"] and rust["tiers"] == python["tiers"]

    # an answer that doesn't read back is priced in Python
    service.setattr(fc, "answer", lambda kind, body, context, check=None: {"engine": ENGINE, "rostered": [], "free_agents": []})
    service.setattr(lvs, "run_cpu", _direct)
    again = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    assert again["players"] == python["players"]
    [row] = rows()
    assert (row["endpoint"], row["error"]) == ("league_values", "ValueError")

    # so is one whose prices aren't numbers (a null rank would only fail later, in the sort)
    def null_rank(kind, body, context, check=None):
        good = answer(kind, body, context)
        good["free_agents"][0]["window_rank"] = None
        return good

    service.setattr(fc, "answer", null_rank)
    with capture_logs() as logs:
        again = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    assert again["players"] == python["players"]
    [failed] = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert failed["detail"] == "the service's window_rank is None"


def test_a_move_is_tested_on_the_engine_s_prices_or_refused_with_its_code(service):
    from tests.unit.test_league_moves import FAS, _league_info, _patch, fit_league

    _patch(service, fit_league(), FAS)
    service.setattr(lps, "run_db", _direct)
    service.setattr(fc, "answer", lambda kind, body, context, check=None: None)
    move = lm.Move(give=(12, 13), get=(21,), partner=2)
    python = asyncio.run(lms.move_test(_league_info(), move, today=MON, runs=500))

    def answer(kind, body, context, check=None):
        assert kind == "league_move" and body["move"] == {"give": [12, 13], "get": [21], "add": [], "drop": [],
                                                          "partner": 2}
        return {**{k: v for k, v in python.items() if k not in ("league_name", "format", "today", "notes",
                                                                 "projection_as_of")},
                "engine": ENGINE, "ms": 40.0}

    service.setattr(fc, "answer", answer)
    service.setattr(lms, "run_cpu", lambda *a, **k: pytest.fail("Python tested it"))
    rust = asyncio.run(lms.move_test(_league_info(), move, today=MON, runs=500))
    LeagueMoveTestData.model_validate(rust)
    assert rust["projection_as_of"] == "2026-11-23" and rust["notes"] == python["notes"]
    assert rust["you"] == python["you"]

    def refuse(kind, body, context, check=None):
        raise BadRequestError("LEAGUE_MOVE_NOT_THEIRS", "Bricks doesn't have that player")

    service.setattr(fc, "answer", refuse)
    with pytest.raises(BadRequestError) as refused:
        asyncio.run(lms.move_test(_league_info(), lm.Move(give=(12,), get=(99,), partner=2), today=MON))
    assert refused.value.error_code == "LEAGUE_MOVE_NOT_THEIRS"


# ------------------------------- step 2b: trades and the line ------------------------------- #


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


def test_trades_are_found_on_the_engine_s_prices_then_python_s(service):
    from schemas.league_moves import LeagueTradesData
    from tests.unit.test_league_moves import FAS, _league_info, _patch, fit_league

    _patch(service, fit_league(), FAS, protected=frozenset({11}))
    service.setattr(lps, "run_db", _direct)
    down = httpx.ConnectError("down")
    _post_answers(service, {fc.PATHS["league_trades"]: down, oc.TRADES_PATH: down})
    real, searched = lm.find_trades, []

    def find_trades(*args, **kwargs):
        searched.append(real(*args, **kwargs))
        return searched[-1]

    service.setattr(lm, "find_trades", find_trades)
    python = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    assert python["trades"], "the made-up league has a trade to find"

    # the service answers find_trades' own fields
    found = dict(searched[0])
    asked = _post_answers(service, {fc.PATHS["league_trades"]: {**found, "engine": ENGINE, "ms": 12.0}})
    service.setattr(lms, "run_cpu", lambda *a, **k: pytest.fail("Python searched"))
    rust = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    LeagueTradesData.model_validate(rust)
    [(path, body, _timeout)] = asked
    assert path == "/v1/league/trades"
    assert body["window"] == {"first": python["window"]["first_matchup"], "last": python["window"]["last_matchup"]}
    assert body["search"] == {"protected": [11], "partner": None, "valued": oc.RUST_VALUED}
    assert [r["league_team_id"] for r in body["league"]["rosters"]] == [r.league_team_id for r in fit_league().rosters]
    assert len(body["league"]["free_agents"]) == len(FAS)
    assert rust["projection_as_of"] == "2026-11-23"
    assert {k: v for k, v in rust.items() if k != "projection_as_of"} == \
        {k: v for k, v in python.items() if k != "projection_as_of"}

    # an answer that doesn't read back: logged, and the search goes on Python's prices
    asked = _post_answers(service, {fc.PATHS["league_trades"]: {**found, "tried": "many", "engine": ENGINE},
                                    oc.TRADES_PATH: down})
    service.setattr(lms, "run_cpu", _direct)
    with capture_logs() as logs:
        again = asyncio.run(lms.find_trades(7, _league_info(), today=MON))
    assert [p for p, _, _ in asked] == ["/v1/league/trades", oc.TRADES_PATH]
    assert again == python
    failed = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert [e["endpoint"] for e in failed] == ["league_trades", "trades_find"]
    assert "tried" in failed[0]["detail"]

    # a trade or move the response can't carry, or a field find_trades reads gone: the same
    move = found["free_agent_moves"][0] if found["free_agent_moves"] else {"add": {"name": "X"}}
    no_gain = {k: v for k, v in move.items() if k != "gain_week"}
    no_start = {k: v for k, v in found.items() if k != "start"}
    for answer in ({**found, "trades": [{}]}, {**found, "partner_free_agent_moves": [{"add": {"name": "X"}}]},
                   {**found, "free_agent_moves": [no_gain]}, no_start):
        answer = {**answer, "engine": ENGINE}
        _post_answers(service, {fc.PATHS["league_trades"]: answer, oc.TRADES_PATH: down})
        with capture_logs() as logs:
            assert asyncio.run(lms.find_trades(7, _league_info(), today=MON)) == python
        assert [e["endpoint"] for e in logs if e["event"] == "optimizer_answer_failed"][0] == "league_trades"
