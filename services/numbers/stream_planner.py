"""
The stream lane's shapes: one day's lineup (`DayPlayer`, `best_lineup`, the most a day's starters
can score) and a player holding the spot for a run of days (`Stretch`).

The stream planner itself runs on the features service (`services.numbers.optimizer_client.answer_plan`):
"Facts in Python, processing in Rust" step 7c deleted the Python planners that answered before.
"""


from __future__ import annotations

from dataclasses import dataclass
from typing import Collection, Mapping, Optional, Sequence

from services.leagues.lineup_planner import ACTIVE_SLOT_IDS

# Points closer than this are equal.
EPS = 1e-9


# ------------------------------- one day's lineup ------------------------------- #


@dataclass(frozen=True)
class DayPlayer:
    """A player in one day's lineup: their projected value if they play that day (0 with no game,
    or out), and the active slots they may fill. `starts`: the chance that a pitcher starts that day."""

    player_id: int
    value: float
    eligible: frozenset[int]
    starts: float = 0.0


def best_lineup(players: Sequence[DayPlayer], slot_counts: Mapping[int, int],
                prefer: Collection[int] = ()) -> tuple[float, frozenset[int]]:
    """The most a day's starters can score, and who scores it. Players are seated highest value
    first, each through an augmenting path that keeps everyone already seated: with the value on
    players alone, this greedy is exact (the seated sets form a matroid). Between players of equal
    value, those in `prefer` are seated first, so a lineup that was already best stays as it was."""
    seats = [slot for slot, count in sorted(slot_counts.items()) if slot in ACTIVE_SLOT_IDS
             for _ in range(max(0, int(count or 0)))]
    owner: list[Optional[int]] = [None] * len(seats)
    preferred = frozenset(prefer)

    def seat(i: int, seen: set[int]) -> bool:
        for j, slot in enumerate(seats):
            if j in seen or slot not in players[i].eligible:
                continue
            seen.add(j)
            holder = owner[j]
            if holder is None or seat(holder, seen):
                owner[j] = i
                return True
        return False

    total = 0.0
    order = sorted(range(len(players)),
                   key=lambda i: (-players[i].value, players[i].player_id not in preferred, players[i].player_id))
    for i in order:
        if players[i].value > EPS and seat(i, set()):
            total += players[i].value
    return total, frozenset(players[i].player_id for i in owner if i is not None)


# ------------------------------- the plan ------------------------------- #


@dataclass(frozen=True)
class Stretch:
    """One player holding the spot from day `start` up to (not including) `end`."""

    player_id: int
    start: int
    end: int
    value: float
