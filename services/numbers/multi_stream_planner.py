"""
The stream planner's shapes: several streamed roster spots planned together, who should hold each
of K spots on each remaining day of the matchup to make the most of the adds left.

The planner runs on the features service (`services.numbers.optimizer_client.answer_plan`, the features
repo's integer program on HiGHS); "Facts in Python, processing in Rust" step 7c deleted the Python
planner that answered before. These are what the stream lanes and Dime send and read: each
candidate (`Streamer`), each switch of a spot (`Switch`) and the plan (`MultiStreamPlan`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from services.numbers.stream_planner import Stretch

# A plan the service's solver hasn't proven by then is returned as found (`optimal` False).
TIME_LIMIT_S = 10.0


@dataclass(frozen=True)
class Streamer:
    """A player who could hold a spot: their value on each day of the horizon if they play (0 with
    no game, or out), the active slots they may fill, the first day they can take a spot (waivers
    clearing; a spot's player now: 0), and their default position (for position limits). Dime's
    holds (services/moves/steering.py): `no_add`, the days they may not be added (a block), and `kept`,
    the days a spot's player may not leave it (a keep; a free agent's is ignored). `starts`: the
    chance that a pitcher starts on each day, for a league that limits starts; none without. `kinds`:
    which of his sport's kinds of player he is on each day, whose slots alone he may fill then; none
    where a sport has one."""

    player_id: int
    values: tuple[float, ...]
    eligible: frozenset[int]
    available_from: int = 0
    position: Optional[int] = None
    no_add: frozenset[int] = frozenset()
    kept: frozenset[int] = frozenset()
    starts: tuple[float, ...] = ()
    kinds: tuple[Optional[int], ...] = ()


@dataclass(frozen=True)
class Switch:
    """Spot `spot` changes hands on day `day`: `drop_id` out, `add_id` in."""

    day: int
    spot: int
    drop_id: int
    add_id: int


@dataclass(frozen=True)
class MultiStreamPlan:
    holder_ids: tuple[int, ...]                  # each spot's player now
    spots: tuple[tuple[int, ...], ...]           # spots[k][d]: who holds spot k on day d
    # Per spot, its players as runs in day order. A run's value is what its player adds to each
    # day's best lineup with the other spots' players in it, so two spots competing for one seat
    # can each be worth less than the day's value together.
    stretches: tuple[tuple[Stretch, ...], ...]
    day_values: tuple[float, ...]                # what the spots' players add to each day's best lineup
    value: float                                 # their sum over the horizon
    hold_value: float                            # the spots' players now kept every day
    adds: int
    switches: tuple[Switch, ...]                 # in day order
    optimal: bool                                # proven best (False: the best found in the time limit)
    marginals: tuple[tuple[float, ...], ...] = ()   # marginals[k][d]: the stretches' values, day by day
    # Per spot: what its player now would add keeping it every day, the other spots as planned. With
    # one spot, `hold_value`.
    hold_values: tuple[float, ...] = ()
    considered: frozenset[int] = frozenset()     # the free agents that could add to a day in a spot

    @property
    def gain(self) -> float:
        return self.value - self.hold_value

    @property
    def first_moves(self) -> tuple[Switch, ...]:
        """The switches to make now: those taking effect on day 0. Empty means keep every spot's
        player today, whatever the plan does later (the lanes re-plan before each day)."""
        return tuple(s for s in self.switches if s.day == 0)
