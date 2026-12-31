"""
services.scoring.stream_value: what a player is worth per game to a stream plan under the
question asked -- the kinds a plan can be valued by, and one category's rate. The
matchup weighting (the category value re-weighted toward the matchup's close
categories) is the features service's since Rust plan step 5d; its own suite checks
it (`fantasy/tests/stats.rs` in the features repo).
"""

import pytest

from services.scoring.models import StatLine
from services.scoring.stream_value import (
    LEAGUE,
    MATCHUP,
    STREAMABLE_CATEGORIES,
    VALUE_KINDS,
    VALUE_LABELS,
    category_rate,
)


@pytest.mark.unit
def test_every_kind_has_a_label_and_only_counting_categories_are_streamable():
    assert set(VALUE_KINDS) == set(VALUE_LABELS)
    assert "fg_pct" not in STREAMABLE_CATEGORIES and "tov" not in STREAMABLE_CATEGORIES
    assert set(STREAMABLE_CATEGORIES) <= set(VALUE_KINDS)
    assert VALUE_KINDS[:2] == (LEAGUE, MATCHUP)


@pytest.mark.unit
def test_a_category_rate_is_the_lines_per_game_figure():
    assert category_rate(StatLine(blk=2.5), "blk") == 2.5
    assert category_rate(StatLine(), "blk") == 0.0 and category_rate(None, "blk") == 0.0
    assert category_rate(StatLine(blk=-0.5), "blk") == 0.0               # never below zero
