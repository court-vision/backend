"""
Integration: a stored pool's category scores asked of the features service (Rust plan steps 5c and 5d).

The stats rankings, a category league's recent value and Dime's matchup values each read their pool
from the stored rows, send it to the service and lay out what comes back. Here the rows are real
(the rolling snapshot, and last season's baseline before a window has games) and the service is
stood in for (`tests.features_standin.stats_categories`, which answers from the request alone), so
what is checked is that the request carries what the stored rows hold, that each reader lays the
answer out as it came, and that a reader the service can't answer is an error. The arithmetic
itself is checked in the features repo (`fantasy/tests/stats.rs`).
"""

import httpx
import pytest
from typestry import features

from cv_core.errors import ServiceUnavailableError
from services import optimizer_shadows
from services.ai import fantasy
from services.player_value_service import PlayerValueService, ValueResult
from services.rankings_service import RankingsService
from services.scoring.resolver import resolve_scoring

from tests import features_standin
from tests.features_standin import stats_categories
from tests.integration.test_category_value_cache_integration import ESPN_IDS, _seed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MARGINS = {"pts": (812.0, 800.5, True), "reb": (301.0, 310.0, True), "ast": (190.0, 190.0, True),
           "stl": (55.0, 49.0, True), "blk": (31.0, 40.0, True), "fg3m": (88.0, 87.0, True),
           "tov": (101.0, 96.0, False), "fg_pct": (0.47, 0.46, True)}
NAMES = [("P3", None), ("p4", None), ("Nobody", None)]

READERS = {
    "rankings": lambda scoring: RankingsService.get_rankings(window=14, format="categories", min_games=1),
    "rankings_three": lambda scoring: RankingsService.get_rankings(window=7, format="categories", min_games=3,
                                                                   categories=["pts", "ft_pct", "tov"]),
    "values": lambda scoring: PlayerValueService.category_values_for(scoring, espn_ids=ESPN_IDS, caller="streamers"),
    "values_by_name": lambda scoring: PlayerValueService.category_values_for(scoring, names=NAMES, caller="streamers"),
    "matchup": lambda scoring: fantasy._matchup_values(scoring, MARGINS, 2.6),
}


async def _every_reader() -> dict:
    """What each of the three readers lays out for the stored pool."""
    scoring = resolve_scoring(None, "categories")
    PlayerValueService.clear_category_cache()      # each pass scores the pool itself
    return {name: await read(scoring) for name, read in READERS.items()}


@pytest.mark.parametrize("rolling", [True, False], ids=["rolling", "baseline"])
async def test_each_reader_sends_the_stored_pool_and_lays_out_the_answer(integration_db, monkeypatch, rolling):
    _seed(rolling=rolling)
    asked = features_standin.serve(monkeypatch, {features.STATS_CATEGORIES: stats_categories})

    out = await _every_reader()

    assert {route for route, _ in asked} == {features.STATS_CATEGORIES}
    # the rankings ask once a board with anyone on it (they never read last season's pool), the
    # values once for the pool however many lists read it, Dime once with the matchup
    assert len(asked) == (4 if rolling else 2)
    assert bool(out["rankings"].data) is rolling and bool(out["rankings_three"].data) is rolling

    # the league's values: every pool player once, on the nine categories' stats, each figure the stored row's
    # (asked in the readers' order: the two boards when there are any, the values, then Dime)
    sent, weighed = asked[-2][1], asked[-1][1]
    assert "matchup" not in sent and len(sent["categories"]) == 9
    answer = {r["id"]: r for r in stats_categories(sent)["rows"]}
    source = "rolling" if rolling else "baseline"
    assert sorted(answer) == list(range(1, 11 if rolling else 13))
    first = next(r for r in sent["rows"] if r["id"] == 1)
    if rolling:
        # player 1's 14-day row: 8 points, 8/4 + 14/30 rebounds (stored to two places), 12 fantasy points a game
        assert first["line"]["pts"] == 8.0 and first["line"]["reb"] == 2.47
        assert first["tiebreak"] == 12.0
    else:
        # last season's totals over his 41 games, a game's worth
        assert first["line"]["pts"] == pytest.approx(8.0) and first["line"]["fga"] == pytest.approx(10.0)
    assert out["values"] == {
        9000 + pid: (ValueResult(answer[pid]["value"], source) if pid in answer else ValueResult(None, None))
        for pid in [*range(1, 13), 999]}
    assert out["values_by_name"] == {"p3": ValueResult(answer[3]["value"], source),
                                     "p4": ValueResult(answer[4]["value"], source),
                                     "nobody": ValueResult(None, None)}

    # Dime: the league's counting categories the read carries (a rate is never weighed), your total and theirs
    assert [m["key"] for m in weighed["matchup"]["margins"]] == [c["key"] for c in weighed["categories"]]
    assert sorted(m["key"] for m in weighed["matchup"]["margins"]) == sorted(k for k in MARGINS if k != "fg_pct")
    assert weighed["matchup"]["games"] == 2.6
    assert {m["key"]: (m["you"], m["opp"]) for m in weighed["matchup"]["margins"]}["tov"] == (101.0, 96.0)
    said = stats_categories(weighed)
    assert out["matchup"].values == {9000 + r["id"]: r["matchup_value"] for r in said["rows"]}
    assert [(w["category"], w["margin"], w["weight"]) for w in out["matchup"].weights] == [
        (w["key"], w["margin"], w["weight"]) for w in said["weights"]]
    assert out["matchup"].kind == fantasy.MATCHUP

    if rolling:
        # the boards: the players with enough games, best first as the service ranked them
        board, three = asked[0][1], asked[1][1]
        assert [c["key"] for c in three["categories"]] == ["pts", "ft_pct", "tov"]
        assert all(r["id"] <= 10 for r in board["rows"]) and len(three["rows"]) < len(board["rows"])
        for resp, payload in ((out["rankings"], board), (out["rankings_three"], three)):
            ranked = stats_categories(payload)["rows"]
            assert [(p.rank, p.id, p.score, p.categories, p.category_z) for p in resp.data] == [
                (place, r["id"], r["score"], r["values"], r["z"]) for place, r in enumerate(ranked, 1)]
            assert resp.meta.pool_size == len(payload["rows"])
    assert optimizer_shadows._take(10) == []


async def test_every_reader_is_an_error_when_the_service_cant_answer(integration_db, monkeypatch):
    _seed()

    def down(payload):
        raise httpx.ConnectError("no route")

    features_standin.serve(monkeypatch, {features.STATS_CATEGORIES: down})
    scoring = resolve_scoring(None, "categories")
    for name, read in READERS.items():
        with pytest.raises(ServiceUnavailableError):
            await read(scoring)
    assert {(r["endpoint"], r["outcome"]) for r in optimizer_shadows._take(20)} == {("stats_categories", "failed")}

    # nothing of the failure is kept: with the service back, every reader answers
    features_standin.serve(monkeypatch, {features.STATS_CATEGORIES: stats_categories})
    out = {name: await read(scoring) for name, read in READERS.items()}
    assert out["rankings"].data and out["values"][ESPN_IDS[0]].value is not None and out["matchup"].values


async def test_without_the_service_set_up_every_reader_is_an_error(integration_db, monkeypatch):
    _seed()
    features_standin.no_service(monkeypatch)
    scoring = resolve_scoring(None, "categories")
    for name, read in READERS.items():
        with pytest.raises(ServiceUnavailableError):
            await read(scoring)
