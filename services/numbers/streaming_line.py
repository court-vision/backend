"""
The streaming line (the Analysis desk plan, step 3): your players against the free agents
optimal streaming would pick up, with your league's adds.

A lane streams one roster spot for a matchup (the stream planner the stream lanes run on). For
one matchup:

- With no lanes your team scores its best lineup each day, every player kept.
- With k lanes, your k weakest players hold them (weakest by what each adds to your
  lineup over the rest of the roster), and the planner streams the k spots together
  with the matchup's adds: who to add, on which day, and whom to keep. It may keep a
  spot's player, so a lane never costs points.
- The team's total with k lanes is the rest of the roster's best lineup each day plus
  what the lanes' players add to it. The best total sets how many lanes are worth
  running: the fewest within a point of the most. Every lane count up to the adds is
  tried (up to `MAX_LANES`): the gains don't always shrink lane by lane, because two
  streamers can compete for the same seats.

The line is a per-game number: the fantasy points per game of the free agents the plan
with the lanes worth running picks up, averaged over the games they're on your roster
for. It's the replacement level: a player whose own points per game are under it is one
the wire matches game for game. Whether to stream him is a separate answer, because the
adds run out: `streamed` is the spots the plan actually streams, and each lane's `gain` is
what it adds in points over the matchup (more games through the spot, not only better
ones).

Adds reset every matchup, so the line is worked out matchup by matchup and averaged over
a window by the pickups' games.

What it can't see: it assumes today's free agents stay free and play as projected,
while other managers pick some up and some adds go to injuries. So the line runs a
little high, and `line_low` is the same average for the plan re-made with one add fewer
and the free agent it gains most from gone: the bottom of its band.

Values are expected points: a player's points per game under the league's scoring at
his chance to play each game (the live projection's timeline, `league_projection`).
Lineups are ESPN's active slots by id. Position limits aren't modeled. A protected
player (`roster_protection`) is never moved into a lane; one on IR is not in the lineup.

The features service works the line out (the Rust port of the planner, `/v1/league/line`, asked by
`services.desks.streaming_line_service`); "Facts in Python, processing in Rust" step 7c deleted the Python
`matchup_line` that answered before. What is here is what the backend knows of your players and the free
agents beside the league request; a line's own shape is the service's contract
(`typestry.features.MatchupLine`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional

from services.numbers import league_projection as lp

# The most lanes tried for one matchup (the stream lanes allow four open at once)
MAX_LANES = 6
DECIMALS = 1


@dataclass(frozen=True)
class LinePlayer:
    """One of your players: his projection, the active slots he may fill (ESPN ids), and
    whether he may hold a lane."""

    espn_id: int
    proj: lp.ProjPlayer
    slots: frozenset[int]
    protected: bool = False         # locked: never streamed
    on_ir: bool = False             # not in the lineup


@dataclass(frozen=True)
class LineFreeAgent:
    espn_id: int
    proj: lp.ProjPlayer
    slots: frozenset[int]
    available_on: Optional[date] = None     # waivers clear: the first day he can hold a spot
