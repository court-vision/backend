"""
The weeks of a team's season still to come, for the Week desk.

`weeks(team)` is the week picker's list: every matchup period after the one ESPN is in, with its
dates and opponent, from the league's schedule: our own copy's (services/leagues/league_reader.py), or one
read of ESPN when it can't say. A playoff round has no opponent until
ESPN seeds it, so it is listed without one. The week itself is `services.desks.team_week.read_ahead`.

ESPN teams only, like the finished weeks (services/desks/past_week_service.py).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Mapping, Optional

from services.leagues.owned_teams import OwnedTeamContext, load_owned_league_info
from cv_core import schedule_service
from cv_core.errors import BadRequestError, NotFoundError
from schemas.common import ApiStatus, FantasyProvider
from schemas.matchup import UpcomingWeek, UpcomingWeeksData, UpcomingWeeksResp
from services.leagues import espn_trim, league_overview, league_reader
from services.leagues.espn_service import EspnService
from services.leagues.matchup_days import fantasy_today
from services.sports import BASKETBALL, SportFacts, facts_of

NOT_READ = "UPCOMING_WEEKS_ESPN_ONLY"
# mSchedule alone answers with no schedule; mMatchupScore's has both sides of every pairing, without their rosters
VIEWS = ["mTeam", "mSettings", "mMatchupScore"]


def opponents(payload: Mapping[str, Any], mine: int) -> dict[int, int]:
    """Whom the team plays in each matchup period the league has scheduled, by ESPN team id."""
    out: dict[int, int] = {}
    for m in league_overview.matchups(payload, categories=False):
        if m.home is not None and m.away is not None and mine in (m.home, m.away):
            out.setdefault(m.matchup, m.away if m.home == mine else m.home)
    return out


def span_of(facts: SportFacts, periods: Optional[dict], matchup: int) -> Optional[tuple[date, date]]:
    """A matchup period's days, by the league's own weeks; None when the calendar has none for it."""
    return facts.calendar.dates_for_scoring_periods(schedule_service.espn_scoring_periods(periods, matchup))


def upcoming(payload: Mapping[str, Any], mine: int, facts: SportFacts = BASKETBALL) -> list[UpcomingWeek]:
    """The league's matchup periods after its current one, soonest first. One our calendar has no
    dates for is left out."""
    sched = (payload.get("settings") or {}).get("scheduleSettings") or {}
    periods = sched.get("matchupPeriods") or {}
    current = (payload.get("status") or {}).get("currentMatchupPeriod") or 0
    regular = sched.get("matchupPeriodCount")
    names = {t.get("id"): league_overview.team_name(t) for t in payload.get("teams") or []}
    against = opponents(payload, mine)
    out: list[UpcomingWeek] = []
    for period in sorted(int(p) for p in periods):
        span = span_of(facts, periods, period)
        if period <= current or span is None:
            continue
        out.append(UpcomingWeek(
            matchup_period=period, start_date=span[0].isoformat(), end_date=span[1].isoformat(),
            opponent_team_name=names.get(against.get(period)), playoffs=bool(regular and period > regular)))
    return out


class UpcomingWeekService:

    @staticmethod
    def is_ahead(team: OwnedTeamContext, period: int) -> bool:
        """Whether a matchup period of the team's league starts after today, by the league's stored
        settings: no provider read. ESPN may still call a week later on its first day
        (`week_desk._other`)."""
        stored: Mapping[str, Any] = (team.league.matchup_periods or {}) if team.league is not None else {}
        facts = facts_of(team.league)
        try:
            span = span_of(facts, stored.get("periods"), period)
        except FileNotFoundError:                   # no calendar for the season
            return False
        return span is not None and span[0] > (fantasy_today() if facts is BASKETBALL else facts.today())

    @staticmethod
    async def weeks(team: OwnedTeamContext) -> UpcomingWeeksResp:
        """Every later week of the team's season, soonest first."""
        info = await load_owned_league_info(team)
        if info.provider != FantasyProvider.ESPN:
            raise NotFoundError(NOT_READ, "Later weeks are read for ESPN teams only")
        league_now = await league_reader.read(team)
        payload = league_now.payload if league_now is not None else await EspnService.fetch_league(info, VIEWS)
        ours = EspnService.resolve_team(info, payload.get("teams") or [])
        if ours is None:
            raise BadRequestError("TEAM_NAME_NOT_IN_LEAGUE",
                                  f"Team '{info.team_name}' not found in league {info.league_id}")
        mine = int(ours["id"])
        weeks = upcoming(payload, mine, facts_of(team.league))
        against = opponents(payload, mine)
        for week in weeks:                          # so opening one asks ESPN for its two rosters alone
            espn_trim.remember_pair(info, week.matchup_period, mine, against.get(week.matchup_period), ahead=True)
        return UpcomingWeeksResp(status=ApiStatus.SUCCESS, message="Upcoming weeks retrieved",
                                 data=UpcomingWeeksData(team_id=team.team_id, weeks=weeks))
