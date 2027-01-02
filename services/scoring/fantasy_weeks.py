"""
The fantasy calendar's weeks as their readers pass them on, and the lineup slots nobody starts in.

A week is its days, and a day is the teams with a game, one with two of them named twice (`SampleWeek`,
built by `week_from_calendar` from the schedule service's weeks for the NBA, where nobody has two). The draft board's request, the league
projection's and the in-season draft's dated calendar all carry weeks in this shape for the
features service, which seats lineups on them (the Draft lab's lineup congestion, a roster's day).
No lineup is matched here since "Facts in Python, processing in Rust" step 5d: the Python matching
that measured the board's congestion went with the board's other Python.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Collection, Mapping

# Lineup slots that hold a rostered player who does not start: bench, IR, and whatever ESPN
# leaves unnamed.
NON_STARTING_SLOTS = frozenset({"BE", "IR", "Rookie", ""})


@dataclass(frozen=True)
class SampleWeek:
    """One fantasy week: per day, the teams with a game."""

    number: int
    days: tuple[Collection[str], ...]


def week_from_calendar(number: int, game_span: int, games: Mapping[str, Mapping]) -> SampleWeek:
    """A calendar week (`{TRICODE: {"dayIdx": true}}`) as per-day team sets.

    Days run `0 .. game_span - 1`, so a merged 14-day week keeps all its days
    and nothing beyond the span is read.
    """
    days: list[frozenset[str]] = []
    for day in range(int(game_span)):
        key = str(day)
        days.append(frozenset(
            str(team) for team, played in (games or {}).items()
            if played and (played.get(key) or played.get(day))
        ))
    return SampleWeek(number=int(number), days=tuple(days))
