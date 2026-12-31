"""Category value: the categories of a league that can be ranked. The fpts-scale scalar that stands
in for avg_points in H2H-category leagues is the features service's since Rust plan step 5d
(`services.numbers.category_scores_engine`, and the Draft lab's board); its own suite checks it."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from services.scoring.category_value import rankable_categories
from services.scoring.resolver import resolve_scoring
from cv_core.scoring_vocab import DEFAULT_CATEGORIES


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
