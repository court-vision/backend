"""
Value over a window (the Analysis desk plan, step 2): every player in a league priced
for any run of its matchups, under the league's own scoring.

A player's worth depends on the weeks it is measured over: value(player, from, to,
league). The same man is worth one thing this week, with four games, and another in
the fantasy playoffs, with nine games and a sprain in between. So each player is
priced over the days of the window still to come, the way the league projection
(`services.league_projection`) reads them:

- `games`: his expected games, each of his NBA team's games in the window at his
  chance to play it (the live projection's timeline). A game already under way today
  (`League.today_left`) counts only for a rostered player it locked in a starting
  slot, and only for what's left of it: a benched or free player can't be moved into
  it any more.
- `value`: his points per game under the league's scoring times those games: what he
  scores if every game he plays counts.
- `started`: for a rostered player, what he adds to his own roster's lineup over the
  window, seated each day in the league's slots as the league projection seats
  rosters. `value - started` sits on the bench.
- `season_value` and the ranks: the same for the rest of the fantasy season, and each
  player's place among every player priced (all the league's rosters and the free
  agents read), so one worth more in the window than over the season shows as such.

The tiers set each roster against the rest of the league: its best player's window
value against the other rosters' best, its second against their second, down the
roster, so a gap shows where it is (the top, the middle, the bench). The tracks split the
same window by where each roster's points come from: its lineup, by position group, its
bench, its depth, and the games it is expected to miss.

A window is a run of matchups (a two-week playoff round counts both weeks), named by a
preset or by its first and last matchup. One under way counts from today.

The features service prices the league (the Rust port, `/v1/league/values`, asked by
`services.league_values_service`); "Facts in Python, processing in Rust" step 7c deleted the Python
`price_league` that answered before. What stays here is pure: the shapes of a price and the windows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from services import league_projection as lp

# this_week: the current matchup; next_4: it and the three after; to_playoffs: the rest of
# the regular season; playoffs: the league's playoff matchups; rest_of_season: all of them
WINDOWS = ("this_week", "next_4", "to_playoffs", "playoffs", "rest_of_season")
DEFAULT_WINDOW = "this_week"
POSITIONS = ("PG", "SG", "SF", "PF", "C")


class WindowError(ValueError):
    """A window the league can't be priced over: its code and a sentence the desk can show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def final_matchup(regular: int, playoff_teams: int, teams: int) -> int:
    """The league's last matchup: the regular season, then a round per halving of the field."""
    return regular + lp.playoff_rounds(min(max(playoff_teams, 0), teams))


def window_range(key: Optional[str], first: Optional[int], last: Optional[int], *,
                 current: int, regular: int, final: int) -> tuple[int, int]:
    """The window's first and last matchup. A first or last matchup given wins over the
    preset (only a first: that one matchup; only a last: from the current one). A window
    under way starts at the current matchup."""
    if first is not None or last is not None:
        lo = first if first is not None else current
        hi = last if last is not None else lo
        if lo > hi:
            raise WindowError("LEAGUE_VALUES_BAD_WINDOW", "The window's first matchup comes after its last")
        if lo < 1 or hi > final:
            raise WindowError("LEAGUE_VALUES_BAD_WINDOW", f"This league's matchups run from 1 to {final}")
    else:
        key = key or DEFAULT_WINDOW
        if key == "playoffs" and final <= regular:
            raise WindowError("LEAGUE_VALUES_NO_PLAYOFFS", "This league has no playoff matchups")
        lo, hi = {
            "this_week": (current, current),
            "next_4": (current, current + 3),
            "to_playoffs": (current, regular),
            "playoffs": (regular + 1, final),
            "rest_of_season": (current, final),
        }.get(key, (None, None))
        if lo is None:
            raise WindowError("LEAGUE_VALUES_BAD_WINDOW", f"Unknown window {key!r}")
        hi = min(hi, final)
    if hi < current or current > final:
        raise WindowError("LEAGUE_VALUES_WINDOW_OVER", "That window is already over")
    return max(lo, current), hi


@dataclass(frozen=True)
class Price:
    """One player priced over the window and the rest of the season."""

    per_game: float
    team_games: int
    games: float
    value: float
    season_games: float
    season_value: float
    started: Optional[float]                # in his own roster's lineup; None for a free agent
    window_rank: int
    season_rank: int


def positions(slots: frozenset[str]) -> list[str]:
    """The positions a player is listed at, off the lineup slots he can fill."""
    return [s for s in POSITIONS if s in slots]
