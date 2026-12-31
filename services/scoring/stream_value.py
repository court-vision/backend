"""
The value function for the stream planners (the CV AI plan, § 5): what a player is
worth per game, when he plays, under the question being asked.

The planners (`services.numbers.stream_planner`, `services.numbers.multi_stream_planner`) take one
scalar per player per day and never ask where it came from; the stream lanes feed
them the board's `avg_points`. This module names the other answers:

- `league`: the league's own measure, as the lanes value players today -- fantasy
  points under its weights, or the category value proxy in a categories league.
- a category (`blk`, ...): that category's per-game rate, for "who should I stream
  for blocks" (`category_rate`). Counting categories only: a rate (FG%, FT%) doesn't
  add up per player, and turnovers can't be streamed for on their own (every player
  adds some), so neither is offered.
- `matchup`: the category value proxy re-weighted toward the categories the
  projected matchup is close in, for "help me win this matchup": a category
  already won or lost by a mile weighs little, a dead heat weighs most.

The matchup weighting is the features service's since Rust plan step 5c
(`fantasy::stats`, asked through `services.numbers.category_scores_engine.matchup_values`),
and no Python works it out since step 5d. Each counting category's projected margin
is measured against what one streamed spot can swing over the days left -- two pool
standard deviations of the per-game stat, times the games a spot plays -- and
weighted

    w = 1 / (1 + (margin / swing)^2)

1 at a dead heat, 1/2 at one swing, 1/10 at three. The weights are renormalised to
sum to the number of categories, so a player's value is the category value proxy
(25 for a pool-average player, 0 at a z-sum of -5) with his z-scores reweighted:
when every category is equally close it is the proxy itself, and when one is in
play it is mostly his standing in that one. With nothing in play every player who
plays is worth the pool average, and the planner falls back to playing the most
games. The shape is a judgment, not a measurement; the eval is where it earns its
keep.

Pure: no I/O. `services.dime.fantasy` loads the lines, the pool and the margins.
"""

from __future__ import annotations

from typing import Optional

from services.scoring.models import StatLine

LEAGUE, MATCHUP = "league", "matchup"
# Higher-is-better counting stats stored at every grain: what a spot can be streamed for.
STREAMABLE_CATEGORIES: tuple[str, ...] = ("pts", "reb", "ast", "stl", "blk", "fg3m")
VALUE_KINDS: tuple[str, ...] = (LEAGUE, MATCHUP, *STREAMABLE_CATEGORIES)
VALUE_LABELS: dict[str, str] = {
    LEAGUE: "value per game", MATCHUP: "matchup value per game",
    "pts": "points per game", "reb": "rebounds per game", "ast": "assists per game",
    "stl": "steals per game", "blk": "blocks per game", "fg3m": "threes per game",
}


def category_rate(line: Optional[StatLine], key: str) -> float:
    """A player's per-game rate in one counting category; 0 with no line."""
    return max(0.0, line.get(key)) if line is not None else 0.0
