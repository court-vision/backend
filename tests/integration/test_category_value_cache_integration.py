"""
Integration: the per-process category value cache against the real pool queries.

A category league values players against the whole rolling pool (last season's
baseline pool before opening night). `PlayerValueService` keeps that pool and
its scores per process for `category_value_cache_ttl_seconds`; these check,
on the real migration chain, that a cached valuation is the uncached one, that
it really does stop reading the tables, and that requests sharing it get one
build between them. The scores are the features service's (Rust plan step 5d:
no Python scores a pool), stood in for here (`tests.features_standin`).
"""

import asyncio
import threading
from datetime import date, datetime, timedelta, timezone

import pytest
from typestry import features

from core.settings import settings
from cv_core.season import previous_season
from cv_core.db.models.nba.player_rolling_stats import PlayerRollingStats
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from services import player_value_service as pvs
from services.player_value_service import PlayerValueService, ValueResult
from services.scoring.resolver import resolve_scoring

from tests import features_standin

TODAY = date.today()
BASELINE_SEASON = previous_season(settings.nba_season)
ESPN_IDS = [9000 + pid for pid in range(1, 13)] + [9999]


def _write_rolling(pid: int) -> None:
    pts = 6 + 2 * pid
    for window in (7, 14, 30):
        PlayerRollingStats.create(
            player=pid, as_of_date=TODAY, window_days=window, gp=2 + pid % 4, fpts=pts * 1.5,
            pts=pts, reb=pts / 4 + window / 30, ast=(pid % 5) + 1, stl=0.5 + pid % 3 / 2, blk=pid % 4 / 3,
            tov=1 + pid % 3, min=30.0, fgm=pts / 2.5, fga=pts / 1.2, fg_pct=0.48,
            fg3m=pid % 4, fg3a=3.0 + pid % 3, fg3_pct=0.33, ftm=1 + pid % 3, fta=2 + pid % 4, ft_pct=0.75,
        )


def _settle() -> None:
    """Date the snapshot's rows an hour back: written last night, not still being written.
    (An UPDATE query, because the model's save() stamps updated_at with now.)"""
    an_hour_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    PlayerRollingStats.update(updated_at=an_hour_ago).execute()


def _seed(players: int = 12, rolling: bool = True, settled: bool = True) -> None:
    for pid in range(1, players + 1):
        Player.create(id=pid, name=f"P{pid}", name_normalized=f"p{pid}", espn_id=9000 + pid)
        pts = 6 + 2 * pid
        if rolling and pid <= players - 2:          # the last two have no game in the window yet
            _write_rolling(pid)
        gp = 40 + pid
        PlayerSeasonStats.create(
            player=pid, team=None, season=BASELINE_SEASON, as_of_date=date(2026, 4, 12), gp=gp,
            fpts=gp * pts, pts=gp * pts, reb=gp * (3 + pid % 6), ast=gp * (1 + pid % 7), stl=gp, blk=gp * (pid % 3),
            tov=gp * 2, min=gp * 30, fgm=gp * 5, fga=gp * (9 + pid % 5), fg3m=gp * (pid % 4), fg3a=gp * 4,
            ftm=gp * 2, fta=gp * 3,
        )
    if settled:
        _settle()


@pytest.fixture
def scored(monkeypatch):
    """The features service stood in for; what it was asked, in order."""
    return features_standin.serve(monkeypatch, {features.STATS_CATEGORIES: features_standin.stats_categories})


def _category(scoring, **kwargs):
    """A category league's values as its readers ask for them: the pool read on a database
    thread, its scores asked of the service."""
    return asyncio.run(PlayerValueService.category_values_for(scoring, caller="streamers", **kwargs))


def _uncached(monkeypatch):
    monkeypatch.setattr(pvs._POOL_CACHE, "ttl_seconds", 0.0)
    monkeypatch.setattr(pvs._SCORED_CACHE, "ttl_seconds", 0.0)


def _valuations():
    cats = resolve_scoring(None, "categories")
    points = resolve_scoring(None)
    return {
        "categories": _category(cats, espn_ids=ESPN_IDS),
        "categories_recent": _category(cats, espn_ids=ESPN_IDS, recent=True),
        "categories_by_name": _category(cats, names=[("P3", None), ("p4", None), ("Nobody", None)]),
        "projection_pool": [row.id for row in PlayerValueService._category_pool(14)[1]],
        "points": PlayerValueService.avg_points_for(points, espn_ids=ESPN_IDS),
    }


@pytest.mark.integration
@pytest.mark.parametrize("rolling", [True, False], ids=["rolling", "baseline"])
def test_cached_valuations_match_the_uncached_queries(integration_db, monkeypatch, scored, rolling):
    _seed(rolling=rolling)

    cold, warm = _valuations(), _valuations()
    # one pool scored for the window and one for the shortest (`recent`), each asked for once
    assert len(scored) == 2
    _uncached(monkeypatch)
    uncached = _valuations()

    assert cold == warm == uncached
    source = "rolling" if rolling else "baseline"
    assert cold["categories"][9001].source == source and cold["categories"][9001].value is not None
    assert cold["categories"][9999] == ValueResult(None, None)
    if rolling:
        assert cold["categories"][9012] == ValueResult(None, None)     # no game in the window yet


@pytest.mark.integration
def test_a_cached_pool_stops_reading_the_tables_until_it_is_dropped(integration_db, scored):
    _seed()
    cats = resolve_scoring(None, "categories")
    before = _category(cats, espn_ids=ESPN_IDS)

    PlayerRollingStats.delete().execute()                              # the snapshot is gone from the table...
    assert _category(cats, espn_ids=ESPN_IDS) == before    # ...but not from the cache

    PlayerValueService.clear_category_cache()
    after = _category(cats, espn_ids=ESPN_IDS)
    assert after[9001].source == "baseline"                            # rebuilt from what the tables hold now


@pytest.mark.integration
def test_requests_valuing_at_once_share_one_build(integration_db, scored):
    _seed()
    cats = resolve_scoring(None, "categories")
    expected = _category(cats, espn_ids=ESPN_IDS)
    PlayerValueService.clear_category_cache()
    del scored[:]
    misses = pvs._POOL_CACHE.stats()["misses"], pvs._SCORED_CACHE.stats()["misses"]

    n = 8
    barrier = threading.Barrier(n)
    results, errors = [None] * n, []

    def worker(i):
        try:
            barrier.wait()
            results[i] = _category(cats, espn_ids=ESPN_IDS)
        except Exception as exc:                                       # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == [] and all(r == expected for r in results)
    assert pvs._POOL_CACHE.stats()["misses"] - misses[0] == 1
    assert pvs._SCORED_CACHE.stats()["misses"] - misses[1] == 1
    assert len(scored) == 1                                            # and the service is asked once


@pytest.mark.integration
def test_a_stale_rolling_snapshot_still_falls_back_to_the_baseline(integration_db, scored):
    """The cache keys on the window, not on a snapshot date, so the freshness rule
    is still the loader's: last April's L14 read in October is no pool at all."""
    _seed()
    PlayerRollingStats.update(as_of_date=TODAY - timedelta(days=120)).execute()
    cats = resolve_scoring(None, "categories")
    out = _category(cats, espn_ids=ESPN_IDS)
    assert out[9001].source == "baseline" and out[9012].source == "baseline"


@pytest.mark.integration
def test_a_snapshot_still_being_written_is_served_but_not_kept(integration_db, scored):
    """data-platform upserts a snapshot row by row outside a transaction. A pool read
    within a minute of its newest row is served but not kept, so the rest of the
    write shows up on the next valuation rather than a TTL later."""
    _seed(settled=False)
    PlayerRollingStats.delete().where(PlayerRollingStats.player > 5).execute()   # the write so far: players 1-5
    cats = resolve_scoring(None, "categories")

    during = _category(cats, espn_ids=ESPN_IDS)
    assert during[9001].source == "rolling" and during[9006] == ValueResult(None, None)

    for pid in range(6, 11):                                           # the write goes on and finishes
        _write_rolling(pid)
    done = _category(cats, espn_ids=ESPN_IDS)
    assert done[9006].source == "rolling" and done[9006].value is not None
    first_five = range(9001, 9006)
    assert [done[e] for e in first_five] != [during[e] for e in first_five]   # rescored against the whole pool

    _settle()                                                          # a minute on, the next load is kept
    misses = pvs._POOL_CACHE.stats()["misses"]
    assert _category(cats, espn_ids=ESPN_IDS) == done
    PlayerRollingStats.delete().execute()
    assert _category(cats, espn_ids=ESPN_IDS) == done     # no longer reads the tables
    assert pvs._POOL_CACHE.stats()["misses"] - misses == 1
