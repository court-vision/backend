"""
A fantasy league as ESPN has it now, read from our own copy of it (Backboard row `next-infra-project`).

    league = await league_reader.read(team)     None: read ESPN yourself
    league.payload                              ESPN's answer about the league, every roster in it
    await league.day(67, team)                  the same with the team's roster of a later scoring period in it
    await league.with_days(periods, team)       several of them, read together
    league.most_owned(100)                      the free agents
    await league_reader.version(team)           the version of the copy, without reading it

The data platform keeps the copy (its services/league_copy.py) and asks ESPN every ten seconds whether a league that
somebody has open has changed. So a page that draws from the copy makes no read of ESPN itself.

Nothing stale is served. The copy is used when ESPN was asked about the league in the last few seconds (FRESH), and
since the last write to a provider, whichever process sent it (core/inflight.py: every read asks, as every request does).
Otherwise the answer is None and the caller reads ESPN, as it did before there was a copy. So does turning the copy off
(LEAGUES_IN_FLOWS on the flows service). A later day that is owed a look, since somebody in the league has made a move,
is read from ESPN too.

**No page waits for the copy.** The first page after a while finds a league that nobody has had open, says that
somebody has now (services/leagues/league_open.py), which has the league looked at right away, and reads ESPN itself meanwhile.
Waiting for that look took twice as long as the page's own read (a second against half of one, Dec 29, 2026): it
is the same read of ESPN, with the flows and the data platform in between. The page's next requests find the copy.

ESPN's own answers can trail a move by a second or so. So for a few seconds after a write (JUST_MOVED) every page
reads ESPN itself, as services/leagues/write_readback.py does to confirm the move: a look made then could keep the league as it
was before the move, and what is kept of it (services/leagues/matchup_hold.py) is shown on several desks.

**An open page is told when the copy has moved on** to another version (gofer's live wire), and reads its league again.
So whatever is kept between requests of what was drawn from a league is kept for the version it was drawn from, and the
page that was told never gets it from before the change.

Who gets it: an account's own team in the league, when the copy was last read with a sign-in of that same user, so
nobody sees a league that their own sign-in no longer opens. Anyone else in the league reads ESPN with their own.
A guest's team has no copy.

Home, the Week desk and the Team desk read this way, and so do the terminal's commands that read the week and what Dime
looks up (services/dime/tools.py). What the copy doesn't keep is still ESPN's to say: whether one player named can be had,
and free agents beyond the ones it has. So is anything that is about to be written: a move is checked against ESPN itself,
in a page, in one of Dime's proposals and in what runs on its own.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

from metrics_client import in_a_row, metric

from core.inflight import last_write, observe_shared_writes, write_epoch
from cv_core.db import league_copy
from cv_core.db.models.league_copies import LeagueCopy
from cv_core.db.models.teams import Team
from cv_core.logging import get_logger
from db.base import run_db
from schemas.league import LeagueSummary
from services.leagues import league_open

if TYPE_CHECKING:       # it imports the routes' dependencies
    from services.leagues.owned_teams import OwnedTeamContext

log = get_logger("league_reader")

FRESH = timedelta(seconds=15)       # an open league is asked about every ten, and the look itself takes a moment
APART = timedelta(seconds=1)        # how far our services' clocks may be apart, when a look is held against a write
JUST_MOVED = timedelta(seconds=10)  # how long every page reads ESPN itself after a write

READ = metric(
    "league.read", "A page that read a league from our copy, and how long it took", subject="league", unit="ms",
    alert=in_a_row(5, level="warning", title="Pages read ESPN instead of our copy of a league",
                   do="The desks work, only slower. The point's reason says what stood in the way. An error is in "
                      "the api's log (league_read_failed). With no roster for the day, search the data platform's log for the "
                      "league."))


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
# Nobody had it open, as a rule. Or ESPN doesn't answer, or the looks have stopped: the data platform, which makes them, says so
NOT_LOOKED = "no look in the last seconds"
MOVED = "a move was sent a moment ago"
ORDINARY = (OTHERS, NOT_LOOKED, MOVED)


async def read(team: OwnedTeamContext) -> Optional[LeagueNow]:
    """The team's league from our copy, as ESPN has it now; None when that can't be said, and for a few seconds after a
    write to a provider. Never raises."""
    league = team.league
    if not league_open.has_copy(league):
        return None
    league_open.opened(league)
    started = time.perf_counter()
    try:
        found, why_not = await _read(league, team.user_id)
    except Exception as exc:
        log.warning("league_read_failed", league_id=league.id, error=f"{type(exc).__name__}: {exc}")
        found, why_not = None, type(exc).__name__
    labels = {"league": league.id, "value": round((time.perf_counter() - started) * 1000)}
    if found is not None:
        READ.ok(**labels)
    elif why_not in ORDINARY:
        READ.refused(why_not, **labels)
    else:
        READ.failed(why_not, **labels)
    return found


async def _read(league: LeagueSummary, user_id: int) -> tuple[Optional[LeagueNow], str]:
    """The league; or None, and why."""
    # As the request did when it began. An answer of Dime's goes on for minutes, and a move that another process
    # sends meanwhile has to count too
    await observe_shared_writes()
    epoch, now = write_epoch(), datetime.now(timezone.utc)
    if now - last_write() < JUST_MOVED:
        return None, MOVED
    last = await run_db("league_reader.last_check", league_copy.last_check, league.id)
    if last is not None and last.user_id != user_id:
        return None, OTHERS
    if last is None or last.at < max(now - FRESH, last_write() + APART):
        return None, NOT_LOOKED
    copy = await run_db("league_reader.read", league_copy.read, league.id)
    if copy is None:
        return None, "no roster for the day"
    if copy.user_id != user_id:         # a look with another member's sign-in came in between
        return None, OTHERS
    return LeagueNow(league.id, user_id, copy.answer, copy.free_agents, copy.version, copy.checked_at, epoch), ""


async def versions(user_id: int) -> dict[int, int]:
    """The version our copy of each league the user has a team in is at. A league we keep no copy of isn't there."""
    return await run_db("league_reader.versions", _versions, user_id)


async def version(team: OwnedTeamContext) -> Optional[int]:
    """The one the team's league is at, for whatever is kept of it. None when we keep no copy of it."""
    return (await versions(team.user_id)).get(team.league_id) if team.league_id is not None else None


def _versions(user_id: int) -> dict[int, int]:
    return dict(LeagueCopy.select(LeagueCopy.league_id, LeagueCopy.version)
                .join(Team, on=(Team.league == LeagueCopy.league)).where(Team.user_id == user_id).tuples())
