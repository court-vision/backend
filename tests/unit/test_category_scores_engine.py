"""
services.category_scores_engine: a pool's category scores worked out by the features service (Rust
plan step 5c), with the reads stubbed (no database) and the service stood in for.

The backend sends a pool of stat lines as the service takes it (`request_of`: the categories, each
player's line on the stats they need, and for Dime the matchup to weigh toward) and reads the
answer back in the shapes its three readers lay out (`scored_of`, `values_of`, `weighed_of`). The
stats rankings, a category league's streamer list and Dime's matchup values each ask the service
first; when it isn't set up, can't answer, or answers something that can't be used, the Python
still answers (until step 5d). The numbers themselves are checked against the Python in the
features repo (`fantasy/tests/stats.rs`).
"""

import asyncio
import json
from collections import deque
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from core.settings import settings
from db import base as db_base
from schemas.common import ApiStatus
from services import category_scores_engine as engine
from services import optimizer_client as oc
from services import optimizer_shadows
from services import player_value_service as pvs
from services.ai import fantasy
from services.ai.fantasy import _weigh_matchup as python_weigh
from services.player_value_service import PlayerValueService, ValueResult
from services.rankings_service import RankingsService
from services.scoring.category_rank import PoolRow, compute_category_scores
from services.scoring.category_value import category_values
from services.scoring.models import CategoryDef, StatLine
from services.scoring.resolver import resolve_scoring
from services import streamer_service
from services.streamer_service import StreamerService

from tests.unit.test_category_value_cache import NINE_CAT, ROLLING

pytestmark = pytest.mark.unit

WEMBY, GUARD, WING, BENCH = 1, 2, 3, 4
PATH = "/v1/stats/categories"


def run(coro):
    return asyncio.run(coro)


def cats(*keys) -> list[CategoryDef]:
    return [CategoryDef.for_key(k) for k in keys]


def row(pid, name, fpts, gp=10, **stats) -> PoolRow:
    return PoolRow(id=pid, name=name, team="SAS" if pid == WEMBY else f"T{pid:02d}", gp=gp,
                   line=StatLine.from_dict(stats), fpts_avg=fpts, fpts_total=round(fpts * gp, 1),
                   espn_id=pid + 500, name_normalized=name.lower())


def pool() -> list[PoolRow]:
    """Three players with games behind them: Wemby, a guard and a wing who never shoots a free throw."""
    return [
        row(WEMBY, "Victor Wembanyama", 55.0, pts=26.0, reb=11.5, blk=3.5, tov=3.0, fgm=9.0, fga=18.0, ftm=5.0, fta=6.0),
        row(GUARD, "Made-up Guard", 38.0, pts=22.0, reb=4.0, blk=0.3, tov=2.5, fgm=8.0, fga=17.5, ftm=4.5, fta=5.0),
        row(WING, "Made-up Wing", 20.0, pts=9.0, reb=5.0, blk=0.6, tov=1.0, fgm=3.5, fga=8.0, ftm=0.0, fta=0.0),
    ]


def answer(rows, keys, *, weighed=False) -> dict:
    """An answer no Python would give for `rows`: the pool backwards, each score its place in it."""
    out = []
    for place, r in enumerate(reversed(list(rows))):
        out.append({"id": r.id, "values": {k: 1.0 + place for k in keys}, "z": {k: 0.5 - place for k in keys},
                    "score": 9.0 - place, "value": 70.0 - place,
                    "matchup_value": (60.0 - place) if weighed else None})
    weights = [{"key": k, "margin": 1.5, "weight": 0.25} for k in keys] if weighed else None
    return {"rows": out, "weights": weights, "ms": 0.4}


# ---- the request -------------------------------------------------------------------------------


def test_a_pool_goes_as_the_service_takes_it():
    body = engine.request_of(pool(), cats("fg_pct", "pts", "tov"))

    json.dumps(body, allow_nan=False)       # nothing in it the wire can't carry
    # a rate goes with the makes and attempts it is made of, a counting stat alone, each with its side
    assert body["categories"] == [
        {"key": "fg_pct", "higher_is_better": True, "numerator": "fgm", "denominator": "fga"},
        {"key": "pts", "higher_is_better": True, "numerator": None, "denominator": None},
        {"key": "tov", "higher_is_better": False, "numerator": None, "denominator": None},
    ]
    # each player's line per game on the stats those categories read and no other, and his fantasy
    # points per game to order equal scores
    assert body["rows"][0] == {"id": WEMBY, "line": {"fga": 18.0, "fgm": 9.0, "pts": 26.0, "tov": 3.0},
                               "tiebreak": 55.0}
    assert [r["id"] for r in body["rows"]] == [WEMBY, GUARD, WING]
    assert "matchup" not in body


def test_a_matchup_goes_with_its_totals_and_the_games_a_spot_plays():
    totals = {"reb": (310.0, 298.5), "pts": (800.0, 812.0), "blk": (40.0, 40.0)}
    body = engine.request_of(pool(), cats("pts", "reb"), totals=totals, games=2.4)

    # the categories asked, in their order; a total nobody asked about stays behind
    assert body["matchup"] == {"margins": [{"key": "pts", "you": 800.0, "opp": 812.0},
                                           {"key": "reb", "you": 310.0, "opp": 298.5}], "games": 2.4}


# ---- the answer --------------------------------------------------------------------------------


def test_the_answer_reads_back_as_the_python_gave_it():
    people, defs = pool(), cats("ft_pct", "pts")
    said = answer(people, ["pts", "ft_pct"])
    said["rows"][0]["values"]["ft_pct"] = None       # the wing: no attempts, no rate to show

    scored = engine.scored_of(said, people, defs)
    # best first as the service ranked them, each on the pool's own row, the categories in the order asked
    assert [s.row for s in scored] == [people[2], people[1], people[0]]
    assert list(scored[0].values) == ["ft_pct", "pts"] and scored[0].values == {"ft_pct": None, "pts": 1.0}
    assert scored[1].z == {"ft_pct": -0.5, "pts": -0.5} and [s.score for s in scored] == [9.0, 8.0, 7.0]

    assert engine.values_of(said) == {WING: (70.0, 9.0), GUARD: (69.0, 8.0), WEMBY: (68.0, 7.0)}

    weighed = engine.weighed_of(answer(people, ["pts", "reb"], weighed=True))
    assert weighed.values == {WING: 60.0, GUARD: 59.0, WEMBY: 58.0}
    assert weighed.weights == [{"key": "pts", "margin": 1.5, "weight": 0.25},
                               {"key": "reb", "margin": 1.5, "weight": 0.25}]


def _broken(change):
    def build(rows, keys, weighed):
        said = answer(rows, keys, weighed=weighed)
        change(said)
        return said
    return build


BROKEN = {
    "not a pool": lambda a: a.update(rows=None),
    "a player short": lambda a: a["rows"].pop(),
    "a player twice": lambda a: a["rows"][1].update(id=a["rows"][0]["id"]),
    "a stranger": lambda a: a["rows"][0].update(id=999),
    "an id that is no number": lambda a: a["rows"][0].update(id=True),
    "a category missing": lambda a: a["rows"][0]["values"].pop("pts"),
    "a z-score missing": lambda a: a["rows"][0]["z"].pop("pts"),
    "a z-score that is no number": lambda a: a["rows"][0]["z"].update(pts=None),
    "a value that is no number": lambda a: a["rows"][0]["values"].update(pts="26"),
    "no score": lambda a: a["rows"][0].pop("score"),
    "a value below zero": lambda a: a["rows"][0].update(value=-0.1),
}
BROKEN_WEIGHED = {
    "no matchup value": lambda a: a["rows"][0].update(matchup_value=None),
    "a matchup value below zero": lambda a: a["rows"][0].update(matchup_value=-1.0),
    "no weights": lambda a: a.update(weights=None),
    "the weights out of order": lambda a: a["weights"].reverse(),
    "a weight above one": lambda a: a["weights"][0].update(weight=1.2),
    "a margin that is no number": lambda a: a["weights"][0].update(margin=None),
}


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_an_answer_that_is_not_the_pool_scored_is_not_used(name):
    people, defs = pool(), cats("pts", "reb")
    said = _broken(BROKEN[name])(people, ["pts", "reb"], False)
    with pytest.raises((ValueError, KeyError, TypeError)):
        engine._check(people, defs, False)(said)


@pytest.mark.parametrize("name", sorted(BROKEN_WEIGHED))
def test_a_matchup_answer_without_its_weights_is_not_used(name):
    people, defs = pool(), cats("pts", "reb")
    said = _broken(BROKEN_WEIGHED[name])(people, ["pts", "reb"], True)
    with pytest.raises((ValueError, KeyError, TypeError)):
        engine._check(people, defs, True)(said)


def test_a_whole_answer_passes_the_check():
    people, defs = pool(), cats("pts", "reb")
    engine._check(people, defs, False)(answer(people, ["pts", "reb"]))
    engine._check(people, defs, True)(answer(people, ["pts", "reb"], weighed=True))


# ---- the whole trip, and the Python behind it ---------------------------------------------------


@pytest.fixture
def service(monkeypatch):
    """The service set up, an empty dashboard queue, and reads that run in place."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_base, "run_db", run_db)
    monkeypatch.setattr(fantasy, "run_db", run_db)
    monkeypatch.setattr(streamer_service, "run_db", run_db)
    PlayerValueService.clear_category_cache()
    yield monkeypatch
    PlayerValueService.clear_category_cache()


def answering(monkeypatch, *, weighed=False):
    """The service stood in for: answers every pool it is sent (`answer`) and keeps what it was asked."""
    asked = []

    def post(path, payload, timeout):
        asked.append((path, payload, timeout))
        rows = [SimpleNamespace(id=r["id"]) for r in payload["rows"]]
        return answer(rows, [c["key"] for c in payload["categories"]], weighed="matchup" in payload)

    monkeypatch.setattr(oc, "post", post)
    return asked


def shadow_rows():
    return [(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)]


def events(logs) -> list[str]:
    return [entry["event"] for entry in logs]


FAILURES = [
    httpx.ConnectError("no route"),
    httpx.ReadTimeout("slow"),
    httpx.HTTPStatusError("503", request=httpx.Request("POST", f"http://features.test{PATH}"),
                          response=httpx.Response(503, json={"error": "starting"})),
    httpx.HTTPStatusError("400", request=httpx.Request("POST", f"http://features.test{PATH}"),
                          response=httpx.Response(400, json={"error": "no", "code": "STATS_BAD_REQUEST"})),
]


def failing(monkeypatch, failure):
    def post(*args, **kwargs):
        raise failure

    monkeypatch.setattr(oc, "post", post)


def test_the_scores_are_the_services_answer(service):
    asked = answering(service)
    people, defs = pool(), cats("pts", "reb")
    with capture_logs() as logs:
        scored = run(engine.scores(people, defs, caller="rankings"))

    [(path, payload, timeout)] = asked
    assert path == PATH and timeout.read == 2.0
    assert payload == engine.request_of(people, defs)
    assert [s.row.id for s in scored] == [WING, GUARD, WEMBY] and [s.score for s in scored] == [9.0, 8.0, 7.0]
    [said] = [entry for entry in logs if entry["event"] == "optimizer_answered"]
    assert said["endpoint"] == "stats_categories" and said["caller"] == "rankings" and said["players"] == 3
    assert "stats_categories_python_answered" not in events(logs)
    assert shadow_rows() == []


@pytest.mark.parametrize("failure", FAILURES)
def test_python_scores_when_the_service_cant(service, failure):
    failing(service, failure)
    people, defs = pool(), cats("pts", "reb")
    with capture_logs() as logs:
        scored = run(engine.scores(people, defs, caller="rankings"))

    assert scored == compute_category_scores(people, defs)
    assert "optimizer_answer_failed" in events(logs)
    [fell] = [entry for entry in logs if entry["event"] == "stats_categories_python_answered"]
    assert fell["caller"] == "rankings" and fell["players"] == 3
    assert shadow_rows() == [("stats_categories", "failed")]


def test_python_scores_when_the_answer_cant_be_used(service):
    service.setattr(oc, "post", lambda *a, **k: {"rows": [], "weights": None, "ms": 0.1})
    people, defs = pool(), cats("pts", "reb")
    with capture_logs() as logs:
        scored = run(engine.scores(people, defs, caller="rankings"))

    assert scored == compute_category_scores(people, defs)
    assert "stats_categories_python_answered" in events(logs)
    assert shadow_rows() == [("stats_categories", "failed")]


def test_without_the_service_the_scores_are_pythons_and_nothing_is_asked(service):
    service.setattr(settings, "features_token", None)
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    people, defs = pool(), cats("pts", "reb")
    with capture_logs() as logs:
        assert run(engine.scores(people, defs, caller="rankings")) == compute_category_scores(people, defs)
        assert engine.pool_values(people, defs, caller="streamers") == category_values(people, defs)
        assert run(engine.matchup_values(people, defs, {"pts": (1.0, 2.0), "reb": (3.0, 1.0)}, 2.0,
                                         caller="matchup_values")) is None

    assert "stats_categories_python_answered" not in events(logs)
    assert shadow_rows() == []


def test_an_empty_pool_asks_nobody(service):
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    defs = cats("pts", "reb")

    assert run(engine.scores([], defs, caller="rankings")) == []
    assert engine.pool_values([], defs, caller="streamers") == {}
    assert run(engine.matchup_values([], defs, {"pts": (1.0, 2.0), "reb": (3.0, 1.0)}, 2.0,
                                     caller="matchup_values")) is None


def test_a_category_that_cant_be_ranked_is_refused_before_anyone_is_asked(service):
    service.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    unranked = [CategoryDef(key="dd", label="DD", higher_is_better=True, is_rate=False)]

    with pytest.raises(ValueError, match="Unsupported ranking category 'dd'"):
        run(engine.scores(pool(), unranked, caller="rankings"))
    with pytest.raises(ValueError, match="Unsupported ranking category 'dd'"):
        engine.pool_values(pool(), unranked, caller="streamers")
    with pytest.raises(ValueError, match="Unsupported ranking category 'dd'"):
        run(engine.matchup_values(pool(), unranked, {"dd": (1.0, 2.0)}, 2.0, caller="matchup_values"))


def test_a_pools_values_are_the_services_for_the_players_with_a_game(service):
    asked = answering(service)
    people = pool() + [row(BENCH, "Made-up Bench", 0.0, gp=0, pts=0.0, reb=0.0)]

    values = engine.pool_values(people, cats("pts", "reb"), caller="streamers")

    # the player with no game is neither scored against nor valued, as `category_values` leaves him
    [(_path, payload, _timeout)] = asked
    assert [r["id"] for r in payload["rows"]] == [WEMBY, GUARD, WING]
    assert values == {WING: (70.0, 9.0), GUARD: (69.0, 8.0), WEMBY: (68.0, 7.0)}


@pytest.mark.parametrize("failure", FAILURES[:2])
def test_python_values_the_pool_when_the_service_cant(service, failure):
    failing(service, failure)
    people = pool() + [row(BENCH, "Made-up Bench", 0.0, gp=0, pts=0.0, reb=0.0)]
    with capture_logs() as logs:
        values = engine.pool_values(people, cats("pts", "reb"), caller="streamers")

    assert values == category_values(people, cats("pts", "reb")) and BENCH not in values
    [fell] = [entry for entry in logs if entry["event"] == "stats_categories_python_answered"]
    assert fell["caller"] == "streamers" and fell["players"] == 3


def test_a_matchups_values_and_weights_are_the_services(service):
    asked = answering(service)
    people, defs = pool(), cats("pts", "reb")
    totals = {"pts": (800.0, 812.0), "reb": (310.0, 298.5)}

    weighed = run(engine.matchup_values(people, defs, totals, 2.4, caller="matchup_values"))

    [(path, payload, _timeout)] = asked
    assert path == PATH and payload == engine.request_of(people, defs, totals=totals, games=2.4)
    assert weighed.values == {WING: 60.0, GUARD: 59.0, WEMBY: 58.0}
    assert [w["key"] for w in weighed.weights] == ["pts", "reb"]


@pytest.mark.parametrize("failure", FAILURES[:2])
def test_a_matchup_the_service_cant_weigh_is_left_to_the_caller(service, failure):
    failing(service, failure)
    with capture_logs() as logs:
        weighed = run(engine.matchup_values(pool(), cats("pts", "reb"), {"pts": (1.0, 2.0), "reb": (3.0, 1.0)}, 2.0,
                                            caller="matchup_values"))

    assert weighed is None
    assert "stats_categories_python_answered" in events(logs)
    assert shadow_rows() == [("stats_categories", "failed")]


def python_service(path, payload, timeout):
    """The service as the backend's own Python would answer, from nothing but what the request carries."""
    defs = [CategoryDef.for_key(c["key"], c["higher_is_better"]) for c in payload["categories"]]
    rows = [PoolRow(id=r["id"], name="", team=None, gp=1, line=StatLine.from_dict(r["line"]),
                    fpts_avg=r["tiebreak"], fpts_total=0.0) for r in payload["rows"]]
    weighed = None
    if "matchup" in payload:
        sides = {c.key: c.higher_is_better for c in defs}
        margins = {m["key"]: (m["you"], m["opp"], sides[m["key"]]) for m in payload["matchup"]["margins"]}
        weighed = python_weigh(rows, defs, margins, payload["matchup"]["games"])
    values = category_values(rows, defs)
    return {
        "rows": [{"id": s.row.id, "values": s.values, "z": s.z, "score": s.score, "value": values[s.row.id][0],
                  "matchup_value": weighed.values[s.row.id] if weighed else None}
                 for s in compute_category_scores(rows, defs)],
        "weights": weighed.weights if weighed else None,
        "ms": 0.9,
    }


def test_the_request_carries_everything_the_python_reads(service):
    """Scored from the request alone, a pool comes back as the Python scores the pool itself: its
    lines, the order of equal scores, turnovers counted against, and the matchup's margins."""
    service.setattr(oc, "post", python_service)
    people = list(ROLLING) + [replace(ROLLING[0], id=7000, espn_id=None, fpts_avg=ROLLING[0].fpts_avg - 1.0),
                              replace(ROLLING[0], id=7001, espn_id=None, fpts_avg=ROLLING[0].fpts_avg + 1.0)]

    assert run(engine.scores(people, NINE_CAT, caller="rankings")) == compute_category_scores(people, NINE_CAT)
    assert engine.pool_values(people, NINE_CAT, caller="streamers") == category_values(people, NINE_CAT)

    counting = [c for c in NINE_CAT if not c.is_rate]
    margins = {c.key: (100.0 + 3.0 * i, 104.0 - 2.0 * i, c.higher_is_better) for i, c in enumerate(counting)}
    totals = {key: (you, opp) for key, (you, opp, _side) in margins.items()}
    weighed = run(engine.matchup_values(people, counting, totals, 3.2, caller="matchup_values"))
    assert weighed == fantasy._weigh_matchup(people, counting, margins, 3.2)
    assert shadow_rows() == []


# ---- the stats rankings ------------------------------------------------------------------------


def rankings(**kwargs):
    return run(RankingsService.get_rankings(window=14, format="categories", categories=["pts", "reb"], **kwargs))


@pytest.fixture
def ranked(service):
    """The rolling pool the rankings read: the three with games, and a fourth a game short of the cut."""
    people = pool() + [row(BENCH, "Made-up Bench", 12.0, gp=1, pts=30.0, reb=12.0)]
    service.setattr(RankingsService, "_load_pool", staticmethod(lambda window: (date(2026, 12, 19), people)))
    service.setattr(RankingsService, "_current_season", staticmethod(lambda: "2026-27"))
    return service


def test_the_rankings_are_laid_out_from_the_services_answer(ranked):
    asked = answering(ranked)

    resp = rankings(min_games=5)

    # only the players with enough games are sent, so they alone are scored against each other
    [(_path, payload, _timeout)] = asked
    assert [r["id"] for r in payload["rows"]] == [WEMBY, GUARD, WING]
    assert resp.status == ApiStatus.SUCCESS
    assert [(p.rank, p.id, p.player_name, p.score) for p in resp.data] == [
        (1, WING, "Made-up Wing", 9.0), (2, GUARD, "Made-up Guard", 8.0), (3, WEMBY, "Victor Wembanyama", 7.0)]
    assert resp.data[2].categories == {"pts": 3.0, "reb": 3.0} and resp.data[2].category_z == {"pts": -1.5, "reb": -1.5}
    assert resp.data[2].team == "SAS" and resp.data[2].gp == 10 and resp.data[2].avg_fpts == 55.0
    assert resp.meta.pool_size == 3 and resp.meta.max_gp == 10


def test_the_rankings_are_pythons_when_the_service_cant(ranked):
    failing(ranked, httpx.ConnectError("no route"))
    with capture_logs() as logs:
        resp = rankings(min_games=5)

    python = compute_category_scores(pool(), cats("pts", "reb"))
    assert [(p.id, p.score, p.categories, p.category_z) for p in resp.data] == [
        (s.row.id, s.score, s.values, s.z) for s in python]
    assert resp.data[0].id == WEMBY
    [fell] = [entry for entry in logs if entry["event"] == "stats_categories_python_answered"]
    assert fell["caller"] == "rankings"


def test_rankings_nobody_qualifies_for_ask_nobody(ranked):
    ranked.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))

    resp = rankings(min_games=50)

    assert resp.data == [] and resp.message == "No players with 50+ games in the L14 window yet"


# ---- a category league's recent value (the streamer list) ---------------------------------------


def league_scoring():
    league = SimpleNamespace(
        id=1, provider="espn", provider_league_id="123", season=2027, name="Made-up League",
        scoring_type="categories", categories=[c.to_json() for c in cats("pts", "reb", "blk")], point_weights={},
        category_win_mode=None, settings_synced_at=datetime(2026, 8, 24), raw_settings={}, matchup_periods={},
        roster_slots={},
    )
    return resolve_scoring(league)


@pytest.fixture
def valued(service):
    """The rolling pool a category league's values are scored over, and how often it is read."""
    loads = []

    def load_pool(window, season=None):
        loads.append(window)
        return date(2026, 12, 19), pool()

    service.setattr(pvs, "load_pool", load_pool)
    service.setattr(pvs, "load_baseline_pool", lambda season=None: pytest.fail("read last season"))
    service.setattr(PlayerValueService, "_rolling_snapshot_written_at",
                    staticmethod(lambda window, as_of: datetime(2026, 12, 19, 9, 0, 0)))
    service.loads = loads
    return service


def test_a_category_leagues_values_are_the_services_asked_once_a_load(valued):
    asked = answering(valued)
    scoring = league_scoring()

    by_id = run(PlayerValueService.category_values_for(scoring, espn_ids=[WEMBY + 500, WING + 500, 999],
                                                       caller="streamers"))
    by_name = run(PlayerValueService.category_values_for(scoring, names=[("Victor Wembanyama", "SAS"), ("Nobody", "SAS")],
                                                         caller="streamers"))

    assert by_id == {WEMBY + 500: ValueResult(68.0, "rolling"), WING + 500: ValueResult(70.0, "rolling"),
                     999: ValueResult(None, None)}
    assert by_name == {"victor wembanyama": ValueResult(68.0, "rolling"), "nobody": ValueResult(None, None)}
    # one read of the pool and one question for it, however many lists are valued from it
    assert valued.loads == [14] and len(asked) == 1
    [(_path, payload, _timeout)] = asked
    assert [c["key"] for c in payload["categories"]] == ["pts", "reb", "blk"]
    # and the sync read finds the same scores without asking or scoring again
    assert PlayerValueService.avg_points_for(scoring, espn_ids=[WEMBY + 500]) == {WEMBY + 500: ValueResult(68.0, "rolling")}
    assert len(asked) == 1


def test_a_category_leagues_values_are_pythons_when_the_service_cant(valued):
    failing(valued, httpx.ReadTimeout("slow"))
    scoring = league_scoring()
    with capture_logs() as logs:
        values = run(PlayerValueService.category_values_for(scoring, espn_ids=[WEMBY + 500, GUARD + 500],
                                                            caller="streamers"))

    python = category_values(pool(), cats("pts", "reb", "blk"))
    assert values == {WEMBY + 500: ValueResult(python[WEMBY][0], "rolling"),
                      GUARD + 500: ValueResult(python[GUARD][0], "rolling")}
    [fell] = [entry for entry in logs if entry["event"] == "stats_categories_python_answered"]
    assert fell["caller"] == "streamers"


def test_nobody_to_value_reads_and_asks_nothing(valued):
    valued.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))

    assert run(PlayerValueService.category_values_for(league_scoring(), espn_ids=[], caller="streamers")) == {}
    assert run(PlayerValueService.category_values_for(league_scoring(), names=[], caller="streamers")) == {}
    assert valued.loads == []


class _Adapter:
    """How ESPN keys a free agent's value: by his ESPN id."""

    @staticmethod
    def player_value_keys(free_agents):
        return {"espn_ids": [f.player_id for f in free_agents]}


def test_the_streamer_list_values_a_category_league_through_the_service(valued):
    asked = answering(valued)
    scoring = league_scoring()
    valued.setattr(PlayerValueService, "scoring_for", staticmethod(lambda league_info, team_id=None: scoring))
    valued.setattr(PlayerValueService, "avg_points_for", staticmethod(lambda *a, **k: pytest.fail("scored on a database thread")))
    free_agents = [SimpleNamespace(player_id=WEMBY + 500), SimpleNamespace(player_id=GUARD + 500)]

    kind, values = run(StreamerService._values(object(), 7, free_agents, 14, _Adapter))

    assert kind == PlayerValueService.value_kind_for(scoring)
    assert values == {WEMBY + 500: ValueResult(68.0, "rolling"), GUARD + 500: ValueResult(69.0, "rolling")}
    assert len(asked) == 1


def test_the_streamer_list_values_a_points_league_from_the_stored_stats(valued):
    valued.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))
    points = SimpleNamespace(is_categories=False)
    seen = {}

    def avg_points_for(scoring, **kwargs):
        seen.update(kwargs)
        return {WEMBY + 500: ValueResult(55.0, "rolling")}

    valued.setattr(PlayerValueService, "scoring_for", staticmethod(lambda league_info, team_id=None: points))
    valued.setattr(PlayerValueService, "avg_points_for", staticmethod(avg_points_for))
    valued.setattr(PlayerValueService, "value_kind_for", staticmethod(lambda scoring: "fpts"))

    kind, values = run(StreamerService._values(object(), 7, [SimpleNamespace(player_id=WEMBY + 500)], 14, _Adapter))

    assert (kind, values) == ("fpts", {WEMBY + 500: ValueResult(55.0, "rolling")})
    assert seen == {"espn_ids": [WEMBY + 500], "days": 14}


# ---- Dime's matchup-weighted values ------------------------------------------------------------


MARGINS = {"pts": (800.0, 812.0, True), "reb": (310.0, 298.5, True), "blk": (40.0, 31.0, True),
           "fg_pct": (0.47, 0.46, True)}


@pytest.fixture
def dime(valued):
    valued.setattr(fantasy, "run_cpu", _in_place)
    return valued


async def _in_place(name, fn, *args, **kwargs):
    return fn(*args, **kwargs)


def test_dimes_matchup_values_are_the_services(dime):
    asked = answering(dime)

    valued_ = run(fantasy._matchup_values(league_scoring(), MARGINS, 2.4))

    [(path, payload, _timeout)] = asked
    assert path == PATH
    # the league's counting categories the matchup read carries, with your total and the opponent's
    assert payload["matchup"] == {"margins": [{"key": "pts", "you": 800.0, "opp": 812.0},
                                              {"key": "reb", "you": 310.0, "opp": 298.5},
                                              {"key": "blk", "you": 40.0, "opp": 31.0}], "games": 2.4}
    # keyed the way the lane reads its players: by ESPN id
    assert valued_.values == {WING + 500: 60.0, GUARD + 500: 59.0, WEMBY + 500: 58.0}
    assert valued_.kind == fantasy.MATCHUP and valued_.notes == []
    assert valued_.weights == [{"category": "pts", "label": "PTS", "margin": 1.5, "weight": 0.25},
                               {"category": "reb", "label": "REB", "margin": 1.5, "weight": 0.25},
                               {"category": "blk", "label": "BLK", "margin": 1.5, "weight": 0.25}]


def test_dimes_matchup_values_are_pythons_when_the_service_cant(dime):
    failing(dime, httpx.ConnectError("no route"))
    with capture_logs() as logs:
        valued_ = run(fantasy._matchup_values(league_scoring(), MARGINS, 2.4))

    python = fantasy._weigh_matchup(pool(), cats("pts", "reb", "blk"), MARGINS, 2.4)
    assert valued_.values == {pid + 500: value for pid, value in python.values.items()}
    assert [(w["category"], w["margin"], w["weight"]) for w in valued_.weights] == [
        (w["key"], w["margin"], w["weight"]) for w in python.weights]
    # the close category (points, 12 behind) weighs more than the one already won (blocks)
    weights = {w["category"]: w["weight"] for w in valued_.weights}
    assert weights["pts"] > weights["blk"]
    [fell] = [entry for entry in logs if entry["event"] == "stats_categories_python_answered"]
    assert fell["caller"] == "matchup_values"


def test_dime_values_as_the_league_when_no_counting_category_is_in_the_read(dime):
    dime.setattr(oc, "post", lambda *a, **k: pytest.fail("asked"))

    valued_ = run(fantasy._matchup_values(league_scoring(), {"fg_pct": (0.47, 0.46, True)}, 2.4))

    assert valued_.values is None and valued_.kind == fantasy.LEAGUE and dime.loads == []
