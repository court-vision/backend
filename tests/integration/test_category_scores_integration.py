"""
Integration: a stored pool's category scores asked of the features service (Rust plan step 5c).

The stats rankings, a category league's recent value and Dime's matchup values each read their pool
from the stored rows, send it to the service and lay out what comes back. Here the rows are real
(the rolling snapshot, and last season's baseline before a window has games) and the service is
stood in for by the backend's own Python working from the request alone, so what is checked is
that the request carries what the stored rows hold and that the answer is laid out as the Python's
is. The arithmetic itself is checked in the features repo (`fantasy/tests/stats.rs`).
"""

import json
from collections import deque

import pytest
from pydantic import SecretStr

from core.settings import settings
from services import category_scores_engine, optimizer_client, optimizer_shadows
from services.ai import fantasy
from services.player_value_service import PlayerValueService
from services.rankings_service import RankingsService
from services.scoring.resolver import resolve_scoring

from tests.integration.test_category_value_cache_integration import ESPN_IDS, _seed
from tests.unit.test_category_scores_engine import python_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MARGINS = {"pts": (812.0, 800.5, True), "reb": (301.0, 310.0, True), "ast": (190.0, 190.0, True),
           "stl": (55.0, 49.0, True), "blk": (31.0, 40.0, True), "fg3m": (88.0, 87.0, True),
           "tov": (101.0, 96.0, False), "fg_pct": (0.47, 0.46, True)}
NAMES = [("P3", None), ("p4", None), ("Nobody", None)]


async def _every_reader():
    """What each of the three readers lays out for the stored pool."""
    scoring = resolve_scoring(None, "categories")
    PlayerValueService.clear_category_cache()      # each pass scores the pool itself
    return {
        "rankings": await RankingsService.get_rankings(window=14, format="categories", min_games=1),
        "rankings_three": await RankingsService.get_rankings(window=7, format="categories", min_games=3,
                                                             categories=["pts", "ft_pct", "tov"]),
        "values": await PlayerValueService.category_values_for(scoring, espn_ids=ESPN_IDS, caller="streamers"),
        "values_by_name": await PlayerValueService.category_values_for(scoring, names=NAMES, caller="streamers"),
        "matchup": await fantasy._matchup_values(scoring, MARGINS, 2.6),
    }


def _no_service(monkeypatch):
    """Nobody is asked, whatever this machine's settings say: the Python scores the pool."""
    monkeypatch.setattr(optimizer_client, "FEATURES_SERVER_ENDPOINT", "")


def _serve(monkeypatch, post):
    """Set the features service up, with `post` standing in for it."""
    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(optimizer_client, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", deque())
    monkeypatch.setattr(optimizer_client, "post", post)


@pytest.mark.parametrize("rolling", [True, False], ids=["rolling", "baseline"])
async def test_the_services_scores_are_laid_out_as_the_pythons(integration_db, monkeypatch, rolling):
    _seed(rolling=rolling)
    _no_service(monkeypatch)
    python = await _every_reader()
    assert python["matchup"].values and python["values"][ESPN_IDS[0]].value is not None
    assert bool(python["rankings"].data) is rolling     # the rankings never read last season's pool

    asked = []

    def post(path, payload, timeout):
        json.dumps(payload, allow_nan=False)        # nothing in it the wire can't carry
        asked.append((path, payload))
        return python_service(path, payload, timeout)

    _serve(monkeypatch, post)

    # The Python answers when the service can't, and it would equal itself: make it fail, so what
    # is compared is the service's answer as each reader lays it out.
    def no_python(*args, **kwargs):
        raise AssertionError("the Python scored the pool")

    monkeypatch.setattr(category_scores_engine, "compute_category_scores", no_python)
    monkeypatch.setattr(category_scores_engine, "category_values", no_python)
    monkeypatch.setattr(fantasy, "_weigh_matchup", no_python)
    served = await _every_reader()

    assert served == python
    assert {path for path, _ in asked} == {"/v1/stats/categories"}
    # the rankings ask once a board with anyone on it, the values once for the pool however many
    # lists read it, Dime once with the matchup
    assert len(asked) == (4 if rolling else 2)
    [weighed] = [payload for _, payload in asked if "matchup" in payload]
    # the league's counting categories; a rate is never weighed
    assert sorted(m["key"] for m in weighed["matchup"]["margins"]) == sorted(k for k in MARGINS if k != "fg_pct")
    assert optimizer_shadows._take(10) == []


async def test_the_scores_are_pythons_when_the_service_cant_answer(integration_db, monkeypatch):
    import httpx

    _seed()
    _no_service(monkeypatch)
    python = await _every_reader()

    def post(path, payload, timeout):
        raise httpx.ConnectError("no route")

    _serve(monkeypatch, post)
    assert await _every_reader() == python
    assert {(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(10)} == {("stats_categories", "failed")}
