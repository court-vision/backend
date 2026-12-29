"""
Telling the flows that somebody has a league open (Backboard row `next-infra-project`), so that our copy of it is
held against ESPN every few seconds instead of every quarter of an hour.

A league is open while requests come in for a team in it: every route that takes a team says so (api/deps.py),
and so does Home for each of the account's. The word goes to the league's object on Restate at most once a
minute from each process, on a task of its own, so no request waits for it. One that is lost is said again a
minute later. A guest's team says nothing: we keep no copy for them. The first word after a while has the league looked
at right away, so the copy is there for the requests that follow (services/league_reader.py).
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, TypeGuard

from core import guests
from core.settings import settings
from schemas.flows import LEAGUE_OPEN, OpenLeague
from schemas.league import LeagueSummary
from services import flows_client

# How often it is said while requests come in, and how long one word holds: two may be lost
SAY_EVERY = 60.0
OPEN_FOR = timedelta(minutes=3)

_quiet_until: dict[int, float] = {}         # league: monotonic seconds
_held: dict[int, tuple[float, float]] = {}  # league: since when it has been open, and until when that holds (the same)
_telling: set[asyncio.Task] = set()


def has_copy(league: Optional[LeagueSummary]) -> TypeGuard[LeagueSummary]:
    """Whether it is one we keep a copy of, for whoever is asking: this season's ESPN leagues, and no guest's."""
    return league is not None and league.provider == "espn" and league.season == settings.espn_year and not guests.asking()


def opened(league: Optional[LeagueSummary]) -> None:
    """Somebody is looking at this league. Neither waits nor raises."""
    if not settings.restate_ingress_url or not has_copy(league):
        return
    now = time.monotonic()
    if now < _quiet_until.get(league.id, 0.0):
        return
    _quiet_until[league.id] = now + SAY_EVERY
    task = asyncio.create_task(_tell(league.id))  # noqa: TID251 holds up nobody's page. A deploy costs one look at a league
    _telling.add(task)      # asyncio itself holds on to a task only weakly
    task.add_done_callback(_telling.discard)


def held_for(league_id: int) -> timedelta:
    """How long the league has been open without a break, as far as this process has said so: for so long our copy of it
    should have been held against ESPN every few seconds. Nothing while the copy is switched off."""
    since, until = _held.get(league_id, (0.0, 0.0))
    now = time.monotonic()
    return timedelta(seconds=now - since) if now < until else timedelta(0)


async def _tell(league_id: int) -> None:
    now = datetime.now(timezone.utc)
    # One word a minute whichever process says it: Restate takes a key once
    key = f"league-open-{league_id}-{int(now.timestamp() // SAY_EVERY)}"
    at = time.monotonic()
    since, until = _held.get(league_id, (at, at))
    _held[league_id] = (since if at < until else at, at + OPEN_FOR.total_seconds())
    if await flows_client.send(LEAGUE_OPEN, league_id, OpenLeague(until=now + OPEN_FOR), idempotency_key=key) is None:
        del _held[league_id]        # no such handler: the copy is switched off
