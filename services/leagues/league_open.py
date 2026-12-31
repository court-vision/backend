"""
Telling the flows that somebody has a league open, or has made a move in it (Backboard row `next-infra-project`), so that our
copy of it is held against ESPN every few seconds instead of every quarter of an hour, and right after the move.

A league is open while requests come in for a team in it: every route that takes a team says so (api/deps.py),
and so does Home for each of the account's. The word goes to the league's object on Restate at most once a
minute from each process, on a task of its own, so no request waits for it. One that is lost is said again a
minute later. A guest's team says nothing: we keep no copy for them. The first word after a while has the league looked
at right away, so the copy is there for the requests that follow (services/leagues/league_reader.py).

A move is told once it is made (services/moves/move_door.py). The league is looked at as soon as ESPN's answers are sure to have
it, and then every open page of it hears of the change. The move doesn't wait for the word and doesn't need it: one
that is lost costs an open league the few seconds to its next look, and until then its pages read ESPN themselves.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Coroutine, Optional, TypeGuard

from core import guests
from core.settings import settings
from cv_core.db.models.teams import Team
from cv_core.logging import get_logger
from cv_core.sports import NBA, sport_of
from db.base import run_db
from schemas.flows import LEAGUE_MOVED, LEAGUE_OPEN, LeagueMoved, OpenLeague
from schemas.league import LeagueSummary
from services.clients import flows_client
from services.leagues.league_service import LeagueService

# How often it is said while requests come in, and how long one word holds. An open page that nobody touches reads
# every five minutes, and hears of a change in between only while its league is asked about every few seconds
SAY_EVERY = 60.0
OPEN_FOR = timedelta(minutes=6)
# How long after a move was made whatever ESPN answers has it. In the 73 moves of Dec 24 to 31, 2026, ESPN showed one within half
# a second, and the answers our looks had 2 to 9 seconds after it always did
SHOWS_BY = timedelta(seconds=2)

log = get_logger("league_open")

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
    _quiet_until[league.id] = now + SAY_EVERY
    _start(_tell(league.id))


def moved(team_id: int, log_id: int) -> None:
    """A move of this team has been made: `log_id` is its row in the log. Neither waits nor raises."""
    if settings.restate_ingress_url:
        _start(_tell_moved(team_id, log_id, datetime.now(timezone.utc)))


def _start(telling: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(telling)  # noqa: TID251 holds up nobody's page or move. A deploy costs one look at a league
    _telling.add(task)      # asyncio itself holds on to a task only weakly
    task.add_done_callback(_telling.discard)


async def _tell(league_id: int) -> None:
    now = datetime.now(timezone.utc)
    # One word a minute whichever process says it: Restate takes a key once
    key = f"league-open-{league_id}-{int(now.timestamp() // SAY_EVERY)}"
    await flows_client.send(LEAGUE_OPEN, league_id, OpenLeague(until=now + OPEN_FOR), idempotency_key=key)


async def _tell_moved(team_id: int, log_id: int, at: datetime) -> None:
    try:
        league = await run_db("league_open.league", _league_of, team_id)
    except Exception as exc:
        log.warning("league_moved_not_told", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return
    if has_copy(league):
        # A moment more than what counts (services/leagues/league_reader.py), for our services' clocks
        look_at = at + SHOWS_BY + timedelta(seconds=0.5)
        await flows_client.send(LEAGUE_MOVED, league.id, LeagueMoved(look_at=look_at), idempotency_key=f"league-moved-{log_id}")


def _league_of(team_id: int) -> Optional[LeagueSummary]:
    team = Team.get_or_none(Team.team_id == team_id)
    return LeagueService.to_summary(team.league) if team is not None else None
