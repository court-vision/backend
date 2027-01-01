"""
A fantasy league as ESPN has it now, read from our own copy of it (Backboard row `next-infra-project`).

    league = await league_reader.read(team)     None: read ESPN yourself
    league.payload                              ESPN's answer about the league, every roster in it
    await league.day(67, team)                  the same with the team's roster of a later scoring period in it
    await league.with_days(periods, team)       several of them, read together
    league.most_owned(100)                      the free agents
    await league_reader.mark(team_id)           which state the league is in, without reading it

The data platform keeps the copy (its services/league_copy.py) and asks ESPN every ten seconds whether a league that
somebody has open has changed. So a page that draws from the copy makes no read of ESPN itself.

Nothing stale is served. The copy is used when ESPN was asked about the league in the last few seconds (FRESH), and
since the last move we sent in that league (league_open.SHOWS_BY after it; the move log says when that was).
Otherwise the answer is None and the caller reads ESPN, as it did before there was a copy. So does turning the copy off
(LEAGUES_IN_FLOWS on the flows service). The later days are looked at a moment after the league is, so they are read from
ESPN until they have been, since the last move that anybody in the league made (`LeagueNow.later_days`).

**No page waits for the copy.** The first page after a while finds a league that nobody has had open, says that
somebody has now (services/leagues/league_open.py), which has the league looked at right away, and reads ESPN itself meanwhile.
Waiting for that look took twice as long as the page's own read (a second against half of one, Dec 29, 2026): it
is the same read of ESPN, with the flows and the data platform in between. The page's next requests find the copy.

ESPN's own answers can trail a move by up to a second. So what was asked in the two seconds after one doesn't count, and
whoever sent it has the league looked at again right after that (services/leagues/league_open.py). Meanwhile its pages read ESPN itself,
as the move's sender does until ESPN shows it (services/leagues/write_readback.py). The pages of every other league go on as they were.
A move that ESPN refused has changed nothing, so it leaves the copy as good as it was.

**An open page is told when the copy has moved on** to another version (gofer's live wire), and reads its league again.
So whatever is kept between requests of what was drawn from a league is kept for the league's mark (`mark`): the version
the copy was at, and the last move of ours. The page that was told never gets what is from before the change, and neither
does the one that sent the move, whichever process answers it.

Who gets it: an account whose own sign-in ESPN took for this league, for the copy itself or in the last hour beside it (the
data platform asks for every account in the league), so nobody sees a league that their own sign-in no longer opens. Anyone
else in it reads ESPN with their own. A guest's team has no copy.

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
from peewee import JOIN, fn

from cv_core.db import league_copy
from cv_core.db.models.league_copies import LeagueCopy
from cv_core.db.models.teams import Team
from cv_core.logging import get_logger
from db.base import run_db
from db.models.roster_moves import NOTHING_CHANGED, RosterMove
from schemas.league import LeagueSummary
from services.leagues import league_open

if TYPE_CHECKING:       # it imports the routes' dependencies
    from services.leagues.owned_teams import OwnedTeamContext

log = get_logger("league_reader")

FRESH = timedelta(seconds=15)       # an open league is asked about every ten, and the look itself takes a moment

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
    payload: dict[str, Any]
    free_agents: Optional[list[dict[str, Any]]]
    checked_at: datetime
    mark: str               # for what is kept of it (`mark`)
    later_days: bool = True     # whether the copy may be asked for them: not when they are from before the last move
    # Who is where in later scoring periods, of those read so far; None: the copy can't tell
    days: Mapping[int, Optional[list[dict[str, Any]]]] = field(default_factory=dict)

    async def with_days(self, periods: Iterable[int], espn_team_id: Optional[int]) -> LeagueNow:
        """The same with who is where in these later scoring periods, read together: on the team alone, or on every
        team when its ESPN id isn't known. Never raises: `day` answers None for one that can't be told."""
        wanted, found = [*periods], {}
        try:
            if self.later_days:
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
NOT_THEIRS = "this account's sign-in hasn't read the league"
# Nobody had it open, as a rule. Or ESPN doesn't answer, or the looks have stopped: the data platform, which makes them, says so
NOT_LOOKED = "no look in the last seconds"
MOVED = "a move was sent a moment ago"
ORDINARY = (NOT_THEIRS, NOT_LOOKED, MOVED)


async def read(team: OwnedTeamContext) -> Optional[LeagueNow]:
    """The team's league from our copy, as ESPN has it now; None when that can't be said, as in the seconds after a move
    in it. Never raises."""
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
    last, days_at, moved_at = await run_db("league_reader.last_check", _last_check, league.id)
    if last is None:
        return None, NOT_LOOKED
    if user_id not in last.readers:
        return None, NOT_THEIRS
    if not _since(last.at, moved_at):
        return None, MOVED
    if last.at < datetime.now(timezone.utc) - FRESH:
        return None, NOT_LOOKED
    copy = await run_db("league_reader.read", league_copy.read, league.id)
    if copy is None:
        return None, "no roster for the day"
    if user_id not in copy.readers:     # a look that ESPN refused them came in between
        return None, NOT_THEIRS
    return LeagueNow(league.id, copy.answer, copy.free_agents, copy.checked_at, _mark(copy.version, moved_at),
                     # None: a look has seen a move since, and `ahead` knows which of them that leaves
                     days_at is None or _since(days_at, moved_at)), ""


def _since(asked: datetime, moved_at: Optional[datetime]) -> bool:
    """Whether ESPN's answer then has the last move."""
    return moved_at is None or asked >= moved_at + league_open.SHOWS_BY


async def marks(user_id: int) -> dict[int, str]:
    """The mark of the league of each of the user's teams, by team."""
    return await run_db("league_reader.marks", _marks, Team.user_id == user_id)


async def mark(team_id: int) -> str:
    """Which state the team's league is in, for whatever is kept of a read of it. Taken before the read, compared with the
    one of now before it is used again."""
    return (await run_db("league_reader.marks", _marks, Team.team_id == team_id)).get(team_id, "")


def _mark(version: Optional[int], moved_at: Optional[datetime]) -> str:
    return f"version {version}, moved {moved_at}"


def _last_check(league_id: int) -> tuple[Optional[league_copy.Check], Optional[datetime], Optional[datetime]]:
    """When ESPN was last asked about the league and about its later days, and when a move in it was last made."""
    # The moves first: one that begins in between is then newer than what is served, and never the other way around
    moved_at = _moved_at(Team.league == league_id).scalar()
    days_at = LeagueCopy.select(LeagueCopy.days_checked_at).where(LeagueCopy.league == league_id).scalar()
    return league_copy.last_check(league_id), days_at, moved_at


def _marks(whose: Any) -> dict[int, str]:
    other: Any = Team.alias()
    moved_at = _moved_at((other.league == Team.league) | (other.team_id == Team.team_id), other)
    return {team_id: _mark(version, at) for team_id, version, at in
            Team.select(Team.team_id, LeagueCopy.version, moved_at)
            .join(LeagueCopy, JOIN.LEFT_OUTER, on=(LeagueCopy.league == Team.league)).where(whose).tuples()}


def _moved_at(whose: Any, team: Any = Team) -> Any:
    """When a move of these teams last began, or was last heard of (services/moves/move_door.py)."""
    return (RosterMove.select(fn.GREATEST(fn.MAX(RosterMove.created_at), fn.MAX(RosterMove.settled_at)))
            .join(team, on=(RosterMove.team == team.team_id)).where(whose & RosterMove.status.not_in(NOTHING_CHANGED)))
