"""
A fantasy league as ESPN has it now, read from our own copy of it (Backboard row `next-infra-project`).

    league = await league_reader.read(team)     None: read ESPN yourself
    league.payload                              ESPN's answer about the league, every roster in it
    await league.day(67, team)                  the same with the team's roster of a later scoring period in it
    await league.with_days(periods, team)       several of them, read together
    league.most_owned(100)                      the free agents

The data platform keeps the copy (its services/league_copy.py) and asks ESPN every ten seconds whether a league that
somebody has open has changed. So a page that draws from the copy makes no read of ESPN itself, and one kept open
doesn't wait for one either.

Nothing stale is served. The copy is used when ESPN was asked about the league in the last few seconds (FRESH), and
since the last write to a provider that this process knows of (core/inflight.py, which hears of every process's).
Otherwise the page has it asked now, through the league's flow, and waits a moment (PATIENCE), and then it takes only
a look that began after the page did: one that was under way may have asked ESPN before the user's own move. Whatever
comes in the way of that, the answer is None and the caller reads ESPN, as it did before there was a copy. So does
turning the copy off (LEAGUES_IN_FLOWS on the flows service). A later day that is owed a look, since somebody in the
league has made a move, is read from ESPN too.

ESPN's own answers can trail a move by a second or so. A desk that shows what a move did right after it was sent says
`unless_just_moved`, and reads ESPN itself for a few seconds, as services/write_readback.py does to confirm the move.

Who gets it: an account's own team in the league, when the copy was last read with a sign-in of that same user, so
nobody sees a league that their own sign-in no longer opens. Anyone else in the league reads ESPN with their own.
A guest's team has no copy.

Home (services/team_overview_service.py) and the Week desk (services/team_week.py) read this way, and with Week the
terminal's commands and Dime's check-ins that read the week. The other desks follow one at a time.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

from metrics_client import in_a_row, metric

from core.inflight import last_write, write_epoch
from cv_core.db import league_copy
from cv_core.logging import get_logger
from db.base import run_db
from schemas.flows import LEAGUE_REFRESH, RefreshLeague
from schemas.league import LeagueSummary
from services import flows_client, league_open

if TYPE_CHECKING:       # it imports the routes' dependencies
    from api.deps import OwnedTeamContext

log = get_logger("league_reader")

FRESH = timedelta(seconds=15)       # an open league is asked about every ten, and the look itself takes a moment
APART = timedelta(seconds=1)        # how far our services' clocks may be apart, when a look is held against a write
JUST_MOVED = timedelta(seconds=10)  # how long a desk that shows a move it sent reads ESPN itself
PATIENCE = 2.0                      # how long a page waits for a look: a third of a second as a rule
REST = 30.0                         # and how long none waits again after a look that didn't come

READ = metric(
    "league.read", "A page that read a league from our copy, and how long it took", subject="league", unit="ms",
    alert=in_a_row(5, level="warning", title="Pages read ESPN instead of our copy of a league",
                   do="Home and Week work, only slower. The point's reason says what stood in the way. If no look came, see the "
                      "flows service's log and the data platform's for the league. If the look was older than the page "
                      "each time, the data platform's clock runs behind the backend's."))


@dataclass(frozen=True)
class LeagueNow:
    """A league as ESPN had it at `checked_at`. Shared by the reads of one page, so nothing changes it."""

    league_id: int
    user_id: int            # whose page it is, and whose sign-in it was read with
    payload: dict[str, Any]
    free_agents: Optional[list[dict[str, Any]]]
    version: int
    checked_at: datetime
    epoch: int              # the write epoch it was read in (core/inflight.py), for what is kept of it
    # Who is where in later scoring periods, of those read so far; None: the copy can't tell
    days: Mapping[int, Optional[list[dict[str, Any]]]] = field(default_factory=dict)

    async def with_days(self, periods: Iterable[int], espn_team_id: Optional[int]) -> LeagueNow:
        """The same with who is where in these later scoring periods, read together: on the team alone, or on every
        team when its ESPN id isn't known. Never raises: `day` answers None for one that can't be told."""
        wanted, found = [*periods], {}
        try:
            found = await run_db("league_reader.ahead", league_copy.ahead, self.league_id, wanted, espn_team_id)
        except Exception as exc:
            log.warning("league_days_failed", league_id=self.league_id, error=f"{type(exc).__name__}: {exc}")
        return replace(self, days={**self.days, **{period: found.get(period) for period in wanted}})

    async def day(self, period: int, espn_team_id: Optional[int]) -> Optional[dict[str, Any]]:
        """ESPN's answer about the league in this scoring period, today's or a later one, with the rosters `with_days`
        reads in it. None when the copy can't tell it now: the caller reads ESPN for it."""
        if period == self.payload["scoringPeriodId"]:
            return self.payload
        league = self if period in self.days else await self.with_days([period], espn_team_id)
        teams = league.days[period]
        if teams is None:
            return None
        now = self.payload["teams"]
        nobody = {**self.payload, "teams": [{k: v for k, v in team.items() if k != "roster"} for team in now]}
        return league_copy.as_answered(nobody, period, teams, as_now=[team for team in now if "roster" in team])

    def most_owned(self, count: int) -> Optional[list[dict[str, Any]]]:
        """The free agents most owned at ESPN, or None when the copy keeps fewer than asked for."""
        if self.free_agents is None or len(self.free_agents) < count:
            return None
        return self.free_agents[:count]


# The ordinary reasons for a page to read ESPN itself. Any other is the copy's fault, and alerts
OTHERS = "read with another member's sign-in"
NO_ANSWER = "espn gave no answer"           # it is down, or takes no sign-in: the page's own read will say which
OFF = "the copy is switched off"            # or gofer doesn't serve it yet
MOVED = "a move was sent a moment ago"
ORDINARY = (OTHERS, NO_ANSWER, OFF, MOVED)

# {league: until when nobody waits for a look at it (monotonic seconds), and why}
_resting: dict[int, tuple[float, str]] = {}
# {league: when this process last had it asked about, and the look that came}
_looked: dict[int, tuple[datetime, datetime]] = {}


async def read(team: OwnedTeamContext, *, unless_just_moved: bool = False) -> Optional[LeagueNow]:
    """The team's league from our copy, as ESPN has it now; None when that can't be said, and, `unless_just_moved`,
    for a few seconds after a move was sent from here (the module's docstring). Never raises."""
    league = team.league
    if not league_open.has_copy(league):
        return None
    started = time.perf_counter()
    try:
        found, how = (None, MOVED) if unless_just_moved and _just_moved() else await _read(league, team.user_id)
    except Exception as exc:
        log.warning("league_read_failed", league_id=league.id, error=f"{type(exc).__name__}: {exc}")
        found, how = None, type(exc).__name__
    labels = {"league": league.id, "value": round((time.perf_counter() - started) * 1000)}
    if found is not None:
        READ.ok(**labels, asked_by=how)
    elif how in ORDINARY:
        READ.refused(how, **labels)
    else:
        READ.failed(how, **labels)
    return found


def _just_moved() -> bool:
    return datetime.now(timezone.utc) - last_write() < JUST_MOVED


async def _read(league: LeagueSummary, user_id: int) -> tuple[Optional[LeagueNow], str]:
    """The league, and who had asked ESPN about it; or None, and why."""
    epoch, now = write_epoch(), datetime.now(timezone.utc)
    last = await run_db("league_reader.last_check", league_copy.last_check, league.id)
    if last is not None and last.user_id != user_id:
        league_open.opened(league)
        return None, OTHERS
    stands = last is not None and last.at >= now - FRESH and _began_after_the_last_write(league.id, last.at)
    if stands:
        league_open.opened(league)
    else:
        why_not = await _refresh(league.id, now)
        if why_not:
            league_open.opened(league)
            return None, why_not
        before, last = last, await run_db("league_reader.last_check", league_copy.last_check, league.id)
        if last is None or last.at < now:
            return None, NO_ANSWER if last == before else "the look was older than the page"
        _looked[league.id] = (now, last.at)
        if last.user_id != user_id:
            return None, OTHERS
    copy = await run_db("league_reader.read", league_copy.read, league.id)
    if copy is None:
        return None, "no roster for the day"
    if copy.user_id != user_id:         # a look with another member's sign-in came in between
        return None, OTHERS
    return (LeagueNow(league.id, user_id, copy.answer, copy.free_agents, copy.version, copy.checked_at, epoch),
            "the beat" if stands else "the page")


def _began_after_the_last_write(league_id: int, looked_at: datetime) -> bool:
    """By the two services' clocks; or it is the look that a page here waited for, which had it begun after the write,
    or a later one."""
    written_at, waited = last_write(), _looked.get(league_id)
    if waited is not None and waited[0] >= written_at and looked_at >= waited[1]:
        return True
    return looked_at >= written_at + APART


async def _refresh(league_id: int, now: datetime) -> Optional[str]:
    """Have ESPN asked about the league now, and wait for it: None, or why no look came. The league counts as open from
    then (`league_open`)."""
    until, why_not = _resting.get(league_id, (0.0, ""))
    if time.monotonic() < until:
        return why_not
    try:
        told = await flows_client.ask(LEAGUE_REFRESH, league_id,
                                      RefreshLeague(asked_at=now, until=now + league_open.OPEN_FOR), seconds=PATIENCE)
        why_not = "no look came"
    except flows_client.NotServed:
        told, why_not = None, OFF
    if told is None:
        _resting[league_id] = (time.monotonic() + REST, why_not)
        return why_not
    league_open.said(league_id)
    return None


def clear() -> None:
    """Forget what is known of every league (tests)."""
    _resting.clear()
    _looked.clear()
