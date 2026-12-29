"""
Telling the flows that somebody has a league open (Backboard row `next-infra-project`), so that our copy of it is
held against ESPN every few seconds instead of every quarter of an hour.

A league is open while requests come in for a team in it: every route that takes a team says so (api/deps.py),
and so does Home for each of the account's. The word goes to the league's object on Restate at most once a
minute from each process, on a task of its own, so no request waits for it. One that is lost is said again a
minute later. A guest's team says nothing: we keep no copy for them. A page that draws from the copy says it in
asking for the copy to be brought up to date (services/league_reader.py).
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, TypeGuard

from core import guests
from core.settings import settings
from cv_core.sports import NBA, sport_of
from schemas.flows import LEAGUE_OPEN, OpenLeague
from schemas.league import LeagueSummary
from services import flows_client

# How often it is said while requests come in, and how long one word holds: two may be lost
SAY_EVERY = 60.0
OPEN_FOR = timedelta(minutes=3)

_quiet_until: dict[int, float] = {}         # league: monotonic seconds
_telling: set[asyncio.Task] = set()


def has_copy(league: Optional[LeagueSummary]) -> TypeGuard[LeagueSummary]:
    """Whether it is one we keep a copy of, for whoever is asking: this season's ESPN basketball leagues, and no guest's.
    The data platform's looks read basketball's alone so far."""
    return (league is not None and league.provider == "espn" and sport_of(league) is NBA
            and league.season == settings.espn_year and not guests.asking())


def opened(league: Optional[LeagueSummary]) -> None:
    """Somebody is looking at this league. Neither waits nor raises."""
    if not settings.restate_ingress_url or not has_copy(league):
        return
    now = time.monotonic()
    if now < _quiet_until.get(league.id, 0.0):
        return
    said(league.id)
    task = asyncio.create_task(_tell(league.id))  # noqa: TID251 holds up nobody's page. A deploy costs one look at a league
    _telling.add(task)      # asyncio itself holds on to a task only weakly
    task.add_done_callback(_telling.discard)


def said(league_id: int) -> None:
    """It has been said just now that the league is open, here or in asking for it to be refreshed (which says so too)."""
    _quiet_until[league_id] = time.monotonic() + SAY_EVERY


async def _tell(league_id: int) -> None:
    now = datetime.now(timezone.utc)
    # One word a minute whichever process says it: Restate takes a key once
    key = f"league-open-{league_id}-{int(now.timestamp() // SAY_EVERY)}"
    await flows_client.send(LEAGUE_OPEN, league_id, OpenLeague(until=now + OPEN_FOR), idempotency_key=key)
