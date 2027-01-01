"""
The provider read behind the live matchup, kept between box score refreshes.

GET /v1/internal/matchups/live/{team_id} answers with two things: the
provider's matchup (a full ESPN or Yahoo league read and a valuation of both
rosters) and tonight's box scores from nba.live_player_stats laid over it. The
box scores are written every 15 seconds; the rosters under them change when
somebody makes a move. A Week desk that reads once per write (core/live_age.py)
would ask the provider four times a minute to learn nothing new.

So a desk that already holds an answer says which one (`reuse_from`: that
answer's `provider_read_ms`), and the provider read behind its next answer may
be one this process made up to HOLD_SECONDS ago. The box scores, the baseline
and the scoring are read fresh every time.

What keeps an old lineup off the screen:

- **No `reuse_from`, no reuse.** A first read always reaches the provider (or our own
  copy of its league, as the provider has it now: services/leagues/league_reader.py), and
  so does the read a desk makes after a move: the frontend leaves the stamp out
  whenever something asked for the matchup again (`readLiveMatchup`).
- **Never across a move or a change of the league.** A kept read carries the league's
  mark from when it began (services/leagues/league_reader.py). Once that is another one it is
  not handed back, so a move Dime or the auto-lineup sent shows on the next poll's
  own provider read, whichever process sent it.
- **Never older than the caller's.** A kept read made before the one the caller
  holds is not handed back. That cannot happen in one process; it is for the
  others, whose kept read could predate what this one served.

Each worker process keeps its own reads, and the desk's own re-reads after a
move never reuse one.

The kept `MatchupResp` is shared between answers, so it is read-only: the live
overlay builds new rows from it and changes nothing on it.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime

from schemas.matchup import MatchupResp

# How long a provider read may stand in for a new one. A desk on the 15 s beat
# then reads the provider on every other poll: every 30 s, as often as it did
# when every poll read it, while the box scores come twice as often.
HOLD_SECONDS = 25.0
# One entry a team with a Week desk open in the last HOLD_SECONDS.
MAX_TEAMS = 256


@dataclass(frozen=True)
class Kept:
    """One provider read of a team's matchup."""

    user_id: int
    matchup: MatchupResp
    read_ms: int        # wall clock, epoch ms: the stamp the answer carries and the caller hands back
    at: float           # monotonic seconds, for its age
    mark: str           # the league's when the read began


_kept: OrderedDict[int, Kept] = OrderedDict()


def keep(user_id: int, team_id: int, matchup: MatchupResp, mark: str, *, as_of: datetime | None = None) -> Kept:
    """Keep a provider read, and hand it back stamped. `mark`: the league's (services/leagues/league_reader.py), taken before the
    provider was read. `as_of`: when the provider had it so, for a matchup drawn from our own copy of the league."""
    wall = time.time()
    read = wall if as_of is None else min(wall, as_of.timestamp())
    kept = Kept(user_id=user_id, matchup=matchup, read_ms=int(read * 1000), at=time.monotonic() - (wall - read), mark=mark)
    _kept[team_id] = kept
    _kept.move_to_end(team_id)
    while len(_kept) > MAX_TEAMS:
        _kept.popitem(last=False)
    return kept


def reusable(user_id: int, team_id: int, reuse_from: int | None, mark: str) -> Kept | None:
    """The kept read that may answer a caller holding `reuse_from`, with the league at `mark` now, if there is one. See the
    module docstring."""
    if reuse_from is None:
        return None
    kept = _kept.get(team_id)
    if kept is None or kept.user_id != user_id:
        return None
    if kept.mark != mark or kept.read_ms < reuse_from or time.monotonic() - kept.at > HOLD_SECONDS:
        del _kept[team_id]
        return None
    return kept


def clear() -> None:
    """Drop every kept read (tests)."""
    _kept.clear()
