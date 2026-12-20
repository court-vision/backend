"""Category value: the fpts-scale scalar that stands in for avg_points in H2H-category leagues, and
the categories of a league that can be ranked. A pool's values are the features service's since
Rust plan step 5d (`services.category_scores_engine`); its own suite checks them."""

import math
from datetime import datetime
from types import SimpleNamespace

import pytest

from services.scoring.category_value import (
    CATEGORY_VALUE_OFFSET,
    CATEGORY_VALUE_SCALE,
    category_value,
    rankable_categories,
)
from services.scoring.resolver import resolve_scoring
from services.scoring.vocab import DEFAULT_CATEGORIES


def _league(scoring_type="points", categories=None, weights=None):
    return SimpleNamespace(
        id=1, provider="espn", provider_league_id="123", season=2027, name="L",
        scoring_type=scoring_type, categories=categories or [], point_weights=weights or {},
        category_win_mode=None, settings_synced_at=datetime(2026, 8, 24),
        raw_settings={}, matchup_periods={}, roster_slots={},
    )


def _cat_json(*keys):
    return [{"key": k, "label": k.upper(), "higher_is_better": k != "tov", "is_rate": k.endswith("_pct")} for k in keys]


@pytest.mark.unit
def test_anchors_on_the_fpts_scale():
    assert category_value(0.0) == CATEGORY_VALUE_OFFSET == 25.0          # a pool-average player
    assert category_value(15.0) == 100.0                                 # a +15 z-sum star
    assert category_value(-5.0) == 0.0                                   # the floor
    assert CATEGORY_VALUE_SCALE == 5.0


@pytest.mark.unit
def test_monotonic_in_z_and_never_negative():
    zs = [-40, -8, -5.01, -5, -4.8, -2.5, 0, 0.25, 1.234, 7.77, 15, 22]
    values = [category_value(z) for z in zs]
    assert values == sorted(values)
    assert all(v >= 0.0 for v in values)
    assert values[zs.index(-4.8)] == 1.0
    assert values[zs.index(22)] == 135.0                                 # no ceiling, only a floor


@pytest.mark.unit
def test_clamps_at_zero_without_negative_zero_and_rounds_to_a_tenth():
    for z in (-5.0, -5.02, -6.0, -100.0):
        v = category_value(z)
        assert v == 0.0 and math.copysign(1.0, v) == 1.0                 # "0.0", never "-0.0"
    assert category_value(1.234) == 31.2 == round(25 + 5 * 1.234, 1)
    assert category_value(0.123456) == 25.6
    assert category_value(-0.01) == 24.9


@pytest.mark.unit
def test_rankable_categories_come_from_the_league_or_fall_back_to_nine_cat():
    eight = resolve_scoring(_league("categories", _cat_json("pts", "blk", "stl", "ast", "reb", "fg3m", "fg_pct", "ft_pct")))
    assert [c.key for c in rankable_categories(eight)] == ["pts", "blk", "stl", "ast", "reb", "fg3m", "fg_pct", "ft_pct"]

    mixed = resolve_scoring(_league("categories", _cat_json("pts", "dd", "fg_pct", "td")))
    assert [c.key for c in rankable_categories(mixed)] == ["pts", "fg_pct"]   # dd/td cannot be ranked from stored stats

    none_rankable = resolve_scoring(_league("categories", _cat_json("dd", "td")))
    assert [c.key for c in rankable_categories(none_rankable)] == DEFAULT_CATEGORIES

    preview = resolve_scoring(_league(weights={"pts": 2.0}), preview="categories")
    assert [c.key for c in rankable_categories(preview)] == DEFAULT_CATEGORIES
    assert [c.key for c in rankable_categories(resolve_scoring(None))] == DEFAULT_CATEGORIES
    assert [c.key for c in rankable_categories(None)] == DEFAULT_CATEGORIES
