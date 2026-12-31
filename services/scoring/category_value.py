"""
Category value: a non-negative, fpts-scale scalar for H2H-category leagues, and which of a
league's categories it is made of.

The lineup optimizer and the streamer finder rank players by one number
(`avg_points`) and assume it behaves like fantasy points: >= 0, additive over
games, roughly 0-100. For category leagues that number is the player's summed
per-category z-score mapped onto that scale:

    value = max(0, 25 + 5 * z_sum)

so a pool-average player is worth ~25, a +15 z-sum star ~100, and anyone at
or below -5 is worth 0. Ordering is exactly the category-rankings ordering.

The features service works the z-scores and the value out ("Facts in Python, processing in Rust",
steps 5c and 5d: `fantasy::stats`, asked through `services.numbers.category_scores_engine`; the Draft
lab's board prices on the same scale). What is here is the backend's part: which categories a
league's value is made of.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from services.scoring.category_rank import RANKABLE_KEYS
from services.scoring.models import CategoryDef
from cv_core.league_scoring import default_categories
from cv_core.sports import NBA, Sport

if TYPE_CHECKING:  # pragma: no cover
    from services.scoring.resolver import ResolvedScoring


def default_category_defs(sport: Sport = NBA) -> list[CategoryDef]:
    return list(default_categories(sport))


def rankable_categories(scoring: Optional["ResolvedScoring"]) -> list[CategoryDef]:
    """The league's categories that can be ranked from stored stats (its sport's standard ones when none
    can). `RANKABLE_KEYS` is what basketball stores; another sport's are ranked as they are."""
    cats = scoring.categories.categories if (scoring is not None and scoring.categories is not None) else []
    rankable = [c for c in cats if c.sport != NBA.key or c.key in RANKABLE_KEYS]
    return rankable or default_category_defs(scoring.sport if scoring is not None else NBA)
