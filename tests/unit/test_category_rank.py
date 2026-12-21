"""
Category rankings: which categories can be ranked from stored stats. The scoring itself (z-scores
over a pool, rate impact, polarity, ordering) is the features service's since Rust plan step 5d,
and its own suite checks it (`fantasy/tests/stats.rs` in the features repo).
"""

import pytest

from services.scoring.category_rank import RANKABLE_KEYS, check_rankable
from services.scoring.models import CategoryDef
from services.scoring.vocab import DEFAULT_CATEGORIES, STATS


def _cats(*keys: str) -> list[CategoryDef]:
    return [CategoryDef.for_key(k) for k in keys]


@pytest.mark.unit
def test_rankable_keys_cover_standard_nine_cat():
    assert set(DEFAULT_CATEGORIES) <= set(RANKABLE_KEYS)
    assert "min" not in RANKABLE_KEYS and "dd" not in RANKABLE_KEYS


@pytest.mark.unit
def test_every_rankable_rate_names_the_makes_and_attempts_it_is_made_of():
    """A rate goes to the service with its makes and attempts (`category_scores_engine.request_of`),
    so each rankable one must name two stored counting stats."""
    rates = [key for key in RANKABLE_KEYS if STATS[key].is_rate]
    assert rates == ["fg_pct", "ft_pct", "fg3_pct"]
    for key in rates:
        d = STATS[key]
        assert d.numerator in RANKABLE_KEYS and d.denominator in RANKABLE_KEYS
        assert not STATS[d.numerator].is_rate and not STATS[d.denominator].is_rate


@pytest.mark.unit
def test_rankable_categories_pass_the_check():
    check_rankable(_cats(*RANKABLE_KEYS))
    check_rankable([])


@pytest.mark.unit
@pytest.mark.parametrize("key", ["min", "dd", "ato", "bogus"])
def test_unsupported_category_raises(key):
    cat = CategoryDef.for_key(key) if key != "bogus" else CategoryDef(key="bogus", label="?")
    with pytest.raises(ValueError, match=key):
        check_rankable(_cats("pts") + [cat])
