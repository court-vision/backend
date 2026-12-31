"""
Moves tested against the league (the Analysis desk plan, step 5): a trade, an add or a
drop re-projected for both teams it touches, and a finder of the trades both teams gain
from. Nothing here sends a move; trades still go through ESPN.

**A move.** Your players out (`give` to a trade partner, `drop` to waivers) and others in
(`get` from the partner, `add` from the free agents). It counts from `from_day`, tomorrow
by default (a trade waits on ESPN's review, a claim on the waiver clock), so the days
before it are played by the rosters as they are. The players received sit on the bench,
where ESPN puts them, until a lineup is set: the projection seats every roster each day
anyway. Each roster must fit the league's spots (every lineup slot and the bench; IR
holds its own). A move that leaves you over is refused, so you pick the drop. A partner
left over drops the player worth least to them over the rest of the season (a trade that
leaves them nobody to drop is refused), and a partner left with a spot the trade opened
picks up the best free agent left (points per game times expected games). That
is a guess at what they'd do, and it is said so.

**Testing one, finding trades.** The features service does both (the Rust ports, `/v1/league/move`
and `/v1/league/trades`, asked by `services.numbers.league_moves_service`): the league is projected twice
with the same runs, as it is and with the moved rosters from the day the move counts, and the
finder values every 1-for-1, 2-for-1 and 1-for-2 trade with every other roster over the window,
after each side's own free-agent moves. Kept: the trades where both sides gain at least `MIN_GAIN`
a week. "Facts in Python, processing in Rust" step 7c deleted the Python `move_test` and
`find_trades` that answered before; what stays here is the move's shape and the checks the desk
words its refusals with.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from services.numbers import league_projection as lp

MIN_GAIN = 1.0              # points a week each side must gain for a found trade to be kept


class MoveError(ValueError):
    """A move that can't be tested: its code and a sentence the desk can show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Move:
    """A move named by ESPN ids. `partner` is the league team id on the other side of a trade."""

    give: tuple[int, ...] = ()
    get: tuple[int, ...] = ()
    add: tuple[int, ...] = ()
    drop: tuple[int, ...] = ()
    partner: Optional[int] = None


def check_search(league: lp.League, partner: Optional[int] = None) -> None:
    """Raise the `MoveError` a trade search of `league` (one team's only, with `partner`) can't
    start for, whichever finder answers it."""
    if league.mine is None:
        raise MoveError("LEAGUE_MOVE_NO_TEAM", "Court Vision could not tell which team in this league is yours")
    if partner is not None and (partner == league.mine or all(r.league_team_id != partner for r in league.rosters)):
        raise MoveError("LEAGUE_MOVE_BAD_PARTNER", "That team isn't another team in your league")
