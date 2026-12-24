"""
Telling the flows that somebody has a league open (Backboard row `next-infra-project`), so that our copy of it is
held against ESPN every few seconds instead of every quarter of an hour.

A league is open while requests come in for a team in it: every route that takes a team says so (api/deps.py),
and so does Home for each of the account's. The word goes to the league's object on Restate at most once a
minute from each process, on a task of its own, so no request waits for it. One that is lost is said again a
minute later.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from core.settings import settings
from schemas.flows import LEAGUE_OPEN, OpenLeague
from schemas.league import LeagueSummary
from services import flows_client

# How often it is said while requests come in, and how long one word holds: two may be lost
SAY_EVERY = 60.0
OPEN_FOR = timedelta(minutes=3)
# The flows service didn't take it: it doesn't serve leagues yet, or is down
NOT_TAKEN = 600.0

_quiet_until: dict[int, float] = {}         # league: monotonic seconds
_telling: set[asyncio.Task] = set()


def opened(league: Optional[LeagueSummary]) -> None:
    """Somebody is looking at this league. Neither waits nor raises."""
    if not settings.restate_ingress_url or league is None:
        return
    if league.provider != "espn" or league.season != settings.espn_year:
        return      # only this season's ESPN leagues have a copy
    now = time.monotonic()
    if now < _quiet_until.get(league.id, 0.0):
        return
    _quiet_until[league.id] = now + SAY_EVERY
    task = asyncio.create_task(_tell(league.id))
    _telling.add(task)      # asyncio itself holds on to a task only weakly
    task.add_done_callback(_telling.discard)


async def _tell(league_id: int) -> None:
    now = datetime.now(timezone.utc)
    # One word a minute whichever process says it: Restate takes a key once
    key = f"league-open-{league_id}-{int(now.timestamp() // SAY_EVERY)}"
    if not await flows_client.send(LEAGUE_OPEN, league_id, OpenLeague(until=now + OPEN_FOR), idempotency_key=key):
        _quiet_until[league_id] = time.monotonic() + NOT_TAKEN
