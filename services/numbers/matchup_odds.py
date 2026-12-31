"""
How much a matchup's week is still in play, read off its win chance: the Home desk orders and
colours its teams by it.

The win chance itself is the league projection's (`services.numbers.league_projection`), or the pricing
engine's (`services.numbers.matchup_whatif`, the features service's `fantasy/src/matchup.rs`, whose points
and categories chance ports what this module guessed from a matchup read's own numbers until step
7d of "Facts in Python, processing in Rust").

Pure: no database, no provider, no clock.
"""

from __future__ import annotations

from typing import Optional

# A win chance within this of 0 or 1 is a week all but settled
DECIDED = 0.03


def closeness(win_chance: Optional[float]) -> float:
    """How much a week is still in play: 1 at a coin flip, 0 once it is settled. A week with no
    win chance counts as half."""
    if win_chance is None:
        return 0.5
    return 1 - abs(2 * min(max(win_chance, 0.0), 1.0) - 1)


def decided(win_chance: Optional[float]) -> bool:
    """The week is all but settled, either way."""
    return win_chance is not None and (win_chance <= DECIDED or win_chance >= 1 - DECIDED)
