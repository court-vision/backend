"""
A team's week, kept between presses on the Week desk.

The desk's math is the features service's (services/desks/week_desk.py), so every press on it, a player
moved or a free agent under the pointer, asks with the team's whole week behind the ask. Reading
that week is the slow part: the provider's matchup, ESPN's board for each day left, tonight's box
scores and our verdicts, a second or more of other people's servers. A press changes none of it.
So the read a desk was last drawn from is kept here, and a press is worked out on it.

What keeps an old week off the screen:

- **The desk says when to read.** Only a press takes the kept week as it stands. The desk's own
  timers, a pushed box score, a return to the tab and everything after a write ask for a new read
  (`schemas.week_desk.Read`), which replaces what is kept.
- **Never across a move or a change of the league.** What is kept carries the league's mark from
  when its read began (services/leagues/league_reader.py). A move Dime, the auto-lineup or another tab
  sent since makes it unusable, and so does one somebody made in ESPN once our copy has it: the
  next press reads the week again.
- **Never for long.** It expires after TTL_S, longer than the slowest timer: a tab nobody has
  read from for that long starts over. One that stays open reads the whole week as often
  (services/desks/week_desk.py, WHOLE_FOR_S), since its timers read only a part of it.

It is kept in Redis (core/shared_state.py), so whichever API process answers a press has it. With
no Redis there is one process, and it keeps its own. A Redis that can't be asked is a week not
kept: the press reads it again.
"""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from typing import Any, Optional

from core import shared_state

# The desk reads on its own at least every 5 minutes (the lineup timer).
TTL_S = 15 * 60.0
# Without Redis: one entry a thing kept, for the teams somebody had open lately.
MAX_OWN = 64

_own: OrderedDict[str, tuple[float, str]] = OrderedDict()


def _name(team_id: int, what: str) -> str:
    # Two builds read and write here while one takes over from the other, so another form of what is kept takes another
    # name (`week:` was the one before)
    return f"desk:{team_id}:{what}"


async def take(user_id: int, team_id: int, what: str, mark: str) -> Optional[dict[str, Any]]:
    """What was kept as `what` for this user's team, or None: never kept, expired, or read with the league at another
    mark than `mark`, the one of now."""
    name = _name(team_id, what)
    if shared_state.configured():
        try:
            text = await shared_state.read_kept(name)
        except shared_state.SharedStateUnavailable:
            return None
    else:
        text = _take_own(name)
    if text is None:
        return None
    kept = json.loads(text)
    if kept["user_id"] != user_id or kept["mark"] != mark:
        return None
    return kept["value"]


async def keep(user_id: int, team_id: int, what: str, value: dict[str, Any], mark: str, *,
               ttl_s: float = TTL_S) -> None:
    """Keep `value`. `mark`: the league's, taken before anything was read."""
    text = json.dumps({"user_id": user_id, "mark": mark, "value": value}, separators=(",", ":"))
    name = _name(team_id, what)
    if shared_state.configured():
        try:
            await shared_state.keep(name, text, ttl_s=ttl_s)
        except shared_state.SharedStateUnavailable:
            pass                                     # logged there; the next press reads it again
        return
    _own[name] = (time.monotonic() + ttl_s, text)
    _own.move_to_end(name)
    while len(_own) > MAX_OWN:
        _own.popitem(last=False)


def _take_own(name: str) -> Optional[str]:
    until, text = _own.get(name, (0.0, ""))
    if time.monotonic() >= until:
        _own.pop(name, None)
        return None
    return text


def clear() -> None:
    """Drop everything this process keeps (tests)."""
    _own.clear()
