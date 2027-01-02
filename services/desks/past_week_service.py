"""
Finished matchup weeks, read from the stored lineups: no provider read.

league.lineup_snapshots holds every team's lineup in each saved team's league for
every finished ESPN day, tagged with its matchup week and that week's opponent
(data-platform `lineup_snapshots`). With the box scores (nba.player_game_stats)
that is all a finished week needs: its days, the opponent, both lineups as they
stood each day, and every player's line. So the Week desk opens any finished
week without asking ESPN.

Two reads:
- `weeks(team)`: every finished week of the season, with its dates, opponent
  and final (the Week desk's week picker).
- `week(team, period)`: one finished week in the current week's shape
  (`/matchups/week/{team}`), every day past and both sides on the lineups that
  counted, plus its `final`.

The final, points leagues: ESPN's own day totals (each stored day's
`applied_stat_total`, the active spots' points) summed over the week when every
day of both sides has one, else our box scores scored with the league's
weights. Category leagues: each side's counted lines summed over the week (rates
from makes and attempts), compared category by category.
`league.daily_matchup_scores` is not read: its row dated D holds the score
through D-1, so no row of a week holds its last day.

A week is finished once ESPN has rolled past its last day (3 AM ET,
`fantasy_today`). ESPN teams only: Yahoo leagues have no stored lineups.

Nobody stores another sport's lineups, so there both reads ask ESPN: its schedule
has every week's opponent and final, and its history the lineups of each day.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Optional

from services.leagues.owned_teams import OwnedTeamContext, load_owned_league_info
from cv_core.errors import BadRequestError, NotFoundError
from db.base import run_db
from cv_core.db.models.lineup_snapshots import LineupSnapshot as SnapshotRow
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.lineup_snapshots import LineupSnapshot
from schemas.matchup import (
    DailyMatchupData,
    MatchupLimit,
    PastWeek,
    PastWeeksData,
    PastWeeksResp,
    WeekFinal,
    WeeklyMatchupData,
    WeeklyMatchupResp,
)
from cv_core import schedule_service
from services.leagues import espn_trim, league_overview
from services.leagues.espn_service import EspnService
from services.leagues.lineup_snapshot_service import (
    LeagueRef,
    LineupSnapshotService,
    _league_rows,
    _load_snapshots,
    league_ref,
    public_league_info,
)
from services.leagues.matchup_days import (
    DayRosters,
    RosterSide,
    comparison_to_schema,
    counted_rows,
    fantasy_today,
    player_stat_line,
)
from services.desks.matchup_history_service import MatchupHistoryService
from services.scoring.limits import matchup_limit, most_of
from services.scoring.models import CategoryComparisonData
from services.scoring.providers.espn_settings import espn_comparison
from services.scoring.resolver import ResolvedScoring, resolve_scoring_for_team
from services.sports import BASKETBALL, SportFacts, facts_of
from services.desks.upcoming_week_service import span_of

NOT_KEPT = "PAST_WEEKS_NOT_KEPT"
FINISHED_VIEWS = ["mTeam", "mSettings", "mMatchup"]     # mMatchup has what each category came to in every week
NOT_STORED = "WEEK_NOT_STORED"
NOT_FINISHED = "WEEK_NOT_FINISHED"


@dataclass(frozen=True)
class TeamDay:
    """One stored team-day, without its players."""
    team_id: int
    team_name: str
    day: date
    period: Optional[int]
    opponent: Optional[int]
    applied: Optional[float]


@dataclass
class StoredWeek:
    period: int
    start: date
    end: date
    own: dict[date, TeamDay] = field(default_factory=dict)   # the team's stored days in the week
    opponent: Optional[int] = None
    on_calendar: bool = True     # spanned by the league's own week; False = by its stored days alone

    @property
    def dates(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range((self.end - self.start).days + 1)]

    @property
    def team_name(self) -> str:
        return self.own[max(self.own)].team_name if self.own else "You"


# ------------------------------- DB (sync; call through run_db) ------------------------------- #


def _team_days(ref: LeagueRef, team_ids: Iterable[int], days: Optional[Iterable[date]] = None) -> list[TeamDay]:
    ids = sorted({int(t) for t in team_ids})
    if not ids:
        return []
    where = _league_rows(ref) & SnapshotRow.provider_team_id.in_(ids)
    if days is not None:
        wanted = sorted(set(days))
        if not wanted:
            return []
        where &= SnapshotRow.nba_date.in_(wanted)
    query = (
        SnapshotRow.select(
            SnapshotRow.provider_team_id, SnapshotRow.team_name, SnapshotRow.nba_date,
            SnapshotRow.matchup_period_id, SnapshotRow.opponent_provider_team_id, SnapshotRow.applied_stat_total,
        )
        .where(where)
        .order_by(SnapshotRow.nba_date)
    )
    return [
        TeamDay(
            team_id=row.provider_team_id, team_name=row.team_name, day=row.nba_date,
            period=row.matchup_period_id, opponent=row.opponent_provider_team_id,
            applied=float(row.applied_stat_total) if row.applied_stat_total is not None else None,
        )
        for row in query
    ]


def _own_id(ref: LeagueRef, info: LeagueInfo) -> Optional[int]:
    """The team's id in its league: saved, else learned from the newest stored day under its name."""
    if info.espn_team_id is not None:
        return int(info.espn_team_id)
    name = (info.team_name or "").strip()
    if not name:
        return None
    row = (
        SnapshotRow.select(SnapshotRow.provider_team_id)
        .where(_league_rows(ref) & (SnapshotRow.team_name == name))
        .order_by(SnapshotRow.nba_date.desc())
        .first()
    )
    return row.provider_team_id if row else None


# ------------------------------- weeks from stored days ------------------------------- #


def week_span(period: int, stored: Iterable[date], matchup_periods: Optional[dict]
              ) -> Optional[tuple[date, date, bool]]:
    """A week's first and last day, and whether they are the calendar's: the league's own
    matchup period mapped onto the calendar, as long as it holds every day stored under that
    week; else the stored days' span."""
    days = sorted(stored)
    span = schedule_service.get_dates_for_scoring_periods(
        schedule_service.espn_scoring_periods(matchup_periods or {}, period)
    )
    if span and (not days or all(span[0] <= d <= span[1] for d in days)):
        return span[0], span[1], True
    return (days[0], days[-1], False) if days else None


def stored_weeks(own: list[TeamDay], matchup_periods: Optional[dict]) -> list[StoredWeek]:
    """The team's stored days grouped into weeks, oldest first. A day joins the week it is
    tagged with; a day stored without a week joins the week its date is in. The opponent
    is the one most of the week's days name, those untagged days included."""
    tagged: dict[int, list[TeamDay]] = {}
    for d in own:
        if d.period is not None:
            tagged.setdefault(d.period, []).append(d)
    weeks: list[StoredWeek] = []
    for period in sorted(tagged):
        span = week_span(period, (d.day for d in tagged[period]), matchup_periods)
        if span is None:
            continue
        week = StoredWeek(period=period, start=span[0], end=span[1], on_calendar=span[2])
        week.own.update({d.day: d for d in tagged[period]})
        weeks.append(week)
    for d in own:
        if d.period is None:
            week = next((w for w in weeks if w.start <= d.day <= w.end and d.day not in w.own), None)
            if week is not None:
                week.own[d.day] = d
    for week in weeks:
        opponents = Counter(d.opponent for d in week.own.values() if d.opponent is not None)
        week.opponent = opponents.most_common(1)[0][0] if opponents else None
    return weeks


def finished_weeks(weeks: list[StoredWeek], today: date) -> list[StoredWeek]:
    """The weeks that are over. A calendar week is over once its last day has passed. A week
    spanned by its stored days alone needs a later week stored too: only finished days are
    stored, so a week still under way also ends before today."""
    latest = max((w.period for w in weeks), default=None)
    return [w for w in weeks if w.end < today and (w.on_calendar or w.period != latest)]


def provider_points(week: StoredWeek, applied: dict[tuple[int, date], Optional[float]], own_id: int
                    ) -> Optional[tuple[float, float]]:
    """ESPN's own totals for the week, when every day of both sides has one."""
    if week.opponent is None:
        return None
    you = opp = 0.0
    for day in week.dates:
        mine, theirs = applied.get((own_id, day)), applied.get((week.opponent, day))
        if mine is None or theirs is None:
            return None
        you += mine
        opp += theirs
    return round(you, 2), round(opp, 2)


def _result(you: float, opp: float) -> str:
    return "win" if you > opp else "loss" if you < opp else "tie"


def points_final(you_name: str, opp_name: str, you: float, opp: float, source: str) -> WeekFinal:
    return WeekFinal(
        your_team_name=you_name, opponent_team_name=opp_name, your_score=you, opponent_score=opp,
        result=_result(you, opp), scoring_format="points", score_source=source,
    )


def _outcome(won: Optional[bool]) -> str:
    return "tie" if won is None else "win" if won else "loss"


def category_final(you_name: str, opp_name: str, cmp: CategoryComparisonData, won: Optional[bool],
                   source: str) -> WeekFinal:
    return WeekFinal(
        your_team_name=you_name, opponent_team_name=opp_name,
        your_score=float(cmp.wins), opponent_score=float(cmp.losses),
        result=_outcome(won),
        scoring_format="categories", category_comparison=comparison_to_schema(cmp), score_source=source,
    )


def final_from_days(days: list[DailyMatchupData], scoring: ResolvedScoring, you_name: str, opp_name: str,
                    espn: Optional[tuple[float, float]]) -> WeekFinal:
    """The week's final from its built days (or ESPN's own points totals when given)."""
    if scoring.is_categories and scoring.categories is not None:
        cats = scoring.categories

        def counted_lines(side: str):
            for d in days:
                team = getattr(d, side)
                for p in counted_rows(team.roster, scoring.sport, active_only=team.roster_source != "current"):
                    line = player_stat_line(p)
                    if line is not None:
                        yield line

        cmp = cats.compare(cats.team_totals(counted_lines("your_team")), cats.team_totals(counted_lines("opponent_team")))
        return category_final(you_name, opp_name, cmp, cats.week_won(cmp), "box_scores")
    if espn is not None:
        return points_final(you_name, opp_name, espn[0], espn[1], "provider")
    you = round(sum(d.your_team.total_fpts or 0.0 for d in days), 2)
    opp = round(sum(d.opponent_team.total_fpts or 0.0 for d in days), 2)
    return points_final(you_name, opp_name, you, opp, "box_scores")


Lineups = dict[tuple[int, date], LineupSnapshot]


def build_week(team_id: int, ref: LeagueRef, own_id: int, week: StoredWeek, today: date) -> WeeklyMatchupData:
    """A finished week, every day past, both sides on the lineups stored for each day."""
    teams = [own_id] + ([week.opponent] if week.opponent is not None else [])
    snaps = _load_snapshots(ref, teams, week.dates)
    you_name, opp_name, days = _on_lineups(team_id, own_id, week, week.dates, today, snaps)
    applied = {key: snap.applied_stat_total for key, snap in snaps.items()}
    final = final_from_days(days, resolve_scoring_for_team(team_id), you_name, opp_name,
                            provider_points(week, applied, own_id))
    return WeeklyMatchupData(matchup_period=week.period, days=days, final=final)


def _on_lineups(team_id: int, own_id: int, week: StoredWeek, dates: list[date], today: date, snaps: Lineups,
                limit: Optional[MatchupLimit] = None) -> tuple[str, str, list[DailyMatchupData]]:
    """Both sides' names and a finished week's days, on each day's own lineups.

    A day with no lineup for a side (rare: the nightly capture heals its
    own gaps) lists that side's roster nearest that day, marked
    `current` like any day with no record, so every player on it counts.
    """
    def side(team: Optional[int], day: date) -> RosterSide:
        snap = snaps.get((team, day)) if team is not None else None
        if snap is None:
            return nearest(team, day)
        return RosterSide(players=list(snap.players), source=snap.source, captured_at=snap.captured_at)

    def nearest(team: Optional[int], day: date) -> RosterSide:
        """A day with no stored lineup: the side's stored roster nearest that day (the earlier
        one on a tie), marked `current` so every player on it counts."""
        stored = [d for d in dates if team is not None and (team, d) in snaps]
        if not stored:
            return RosterSide()
        near = min(stored, key=lambda d: (abs((d - day).days), d))
        return RosterSide(players=list(snaps[(team, near)].players), source="current")

    def stand_in(team: Optional[int]) -> list:
        stored = [snaps[(team, d)] for d in dates if team is not None and (team, d) in snaps]
        return list(stored[-1].players) if stored else []

    def name_of(team: Optional[int], default: str) -> str:
        stored = [snaps[(team, d)] for d in dates if team is not None and (team, d) in snaps]
        return stored[-1].team_name if stored else default

    you_name = name_of(own_id, week.team_name)
    opp_name = name_of(week.opponent, "Opponent")
    md = SimpleNamespace(
        matchup_period=week.period,
        matchup_period_start=week.start.isoformat(),
        matchup_period_end=week.end.isoformat(),
        your_team=SimpleNamespace(team_name=you_name, team_id=own_id, roster=stand_in(own_id)),
        opponent_team=SimpleNamespace(team_name=opp_name, team_id=week.opponent or 0, roster=stand_in(week.opponent)),
        limit=limit,
    )
    rosters = {d: DayRosters(your=side(own_id, d), opp=side(week.opponent, d)) for d in dates}
    built = MatchupHistoryService._build_weekly_from_db(md, team_id, dates, week.start, today, rosters).data
    return you_name, opp_name, built.days


def _finished_week(team_id: int, ref: LeagueRef, info: LeagueInfo, matchup_periods: dict, period: int,
                   today: date) -> WeeklyMatchupData:
    own_id = _own_id(ref, info)
    if own_id is None:
        raise NotFoundError(NOT_STORED, "No lineup of this team is stored yet")
    weeks = stored_weeks(_team_days(ref, [own_id]), matchup_periods)
    week = next((w for w in weeks if w.period == period), None)
    if week is None:
        raise NotFoundError(NOT_STORED, f"Week {period}'s lineups aren't stored")
    if period not in {w.period for w in finished_weeks(weeks, today)}:
        raise BadRequestError(NOT_FINISHED, f"Week {period} isn't over yet")
    return build_week(team_id, ref, own_id, week, today)


def _season(team_id: int, ref: LeagueRef, info: LeagueInfo, matchup_periods: dict, today: date) -> PastWeeksData:
    own_id = _own_id(ref, info)
    if own_id is None:
        return PastWeeksData(team_id=team_id, weeks=[])
    weeks = finished_weeks(stored_weeks(_team_days(ref, [own_id]), matchup_periods), today)
    opponents = {w.opponent for w in weeks if w.opponent is not None}
    their_days = _team_days(ref, opponents, [d for w in weeks for d in w.dates]) if opponents else []
    scoring = resolve_scoring_for_team(team_id)

    out: list[PastWeek] = []
    for week in weeks:
        theirs = [d for d in their_days if d.team_id == week.opponent and week.start <= d.day <= week.end]
        opp_name = theirs[-1].team_name if theirs else None
        espn = None
        if not scoring.is_categories:
            applied = {(own_id, d.day): d.applied for d in week.own.values()}
            applied.update({(d.team_id, d.day): d.applied for d in theirs})
            espn = provider_points(week, applied, own_id)
        if espn is not None:
            final = points_final(week.team_name, opp_name or "Opponent", espn[0], espn[1], "provider")
        else:
            # Category leagues, and a points week short of ESPN's totals: built from the box scores.
            final = build_week(team_id, ref, own_id, week, today).final
        out.append(PastWeek(
            matchup_period=week.period, start_date=week.start.isoformat(), end_date=week.end.isoformat(),
            opponent_team_name=opp_name or (final.opponent_team_name if final else None),
            days=len(week.dates), stored_days=len(week.own), final=final,
        ))
    return PastWeeksData(team_id=team_id, weeks=out)


# ------------------------------- the service ------------------------------- #


def _espn_info(team: OwnedTeamContext) -> LeagueInfo:
    info = public_league_info(team)
    if info.provider != FantasyProvider.ESPN:
        raise NotFoundError(NOT_KEPT, "Past weeks are kept for ESPN teams only")
    return info


def _matchup_periods(team: OwnedTeamContext) -> dict:
    return dict(getattr(team.league, "matchup_periods", None) or {}) if team.league is not None else {}


# ------------------------------- the sports whose lineups nobody stores nightly ------------------------------- #


@dataclass(frozen=True)
class Scheduled:
    """A finished matchup of one team, as ESPN's schedule has it."""
    period: int
    start: date
    end: date
    you: Mapping[str, Any]              # each side as ESPN sends it
    opponent: Mapping[str, Any]
    your_name: str
    opponent_name: str
    won: Optional[bool]                 # None: a tie
    decimals: int                       # of its sport's scores

    def final(self, scoring: ResolvedScoring) -> WeekFinal:
        if scoring.categories is None:
            you, opp = (round(float(side.get("totalPoints") or 0.0), self.decimals) for side in (self.you, self.opponent))
            final = points_final(self.your_name, self.opponent_name, you, opp, "provider")
            return final.model_copy(update={"result": _outcome(self.won)})
        cmp = espn_comparison(self.you, self.opponent, scoring.categories, scoring.sport)
        return category_final(self.your_name, self.opponent_name, cmp, self.won, "provider")


def scheduled(payload: Mapping[str, Any], mine: int, facts: SportFacts) -> list[Scheduled]:
    """A team's finished matchups, first to last."""
    names = {t.get("id"): league_overview.team_name(t) for t in payload.get("teams") or []}
    periods = ((payload.get("settings") or {}).get("scheduleSettings") or {}).get("matchupPeriods") or {}
    out: list[Scheduled] = []
    for m in payload.get("schedule") or []:
        home, away, winner = m.get("home") or {}, m.get("away") or {}, m.get("winner")
        ids = (home.get("teamId"), away.get("teamId"))
        if winner not in ("HOME", "AWAY", "TIE") or mine not in ids or None in ids:
            continue
        span = span_of(facts, periods, int(m["matchupPeriodId"]))
        if span is None:
            continue
        you, opponent = (home, away) if ids[0] == mine else (away, home)
        out.append(Scheduled(
            period=int(m["matchupPeriodId"]), start=span[0], end=span[1], you=you, opponent=opponent,
            your_name=names.get(mine) or "", opponent_name=names.get(opponent["teamId"]) or "Opponent",
            won=None if winner == "TIE" else (winner == "HOME") == (you is home), decimals=facts.score_decimals))
    return sorted(out, key=lambda week: week.period)


def scheduled_finals(weeks: Iterable[Scheduled], scoring: ResolvedScoring, facts: SportFacts) -> list[PastWeek]:
    def one(w: Scheduled) -> PastWeek:
        days = facts.steps(w.start, w.end) + 1
        return PastWeek(
            matchup_period=w.period, start_date=w.start.isoformat(), end_date=w.end.isoformat(),
            # ESPN holds the lineups of all its days
            opponent_team_name=w.opponent_name, days=days, stored_days=days, final=w.final(scoring))
    return [one(w) for w in weeks]


def _full_limit(settings: Mapping[str, Any], facts: SportFacts, days: int) -> Optional[MatchupLimit]:
    """The league's limit as a week of so many days began."""
    most = most_of(settings, facts.sport)
    return None if most is None else matchup_limit(most, facts.sport, days, (None, None), (0.0, 0.0))


async def _finished(team: OwnedTeamContext, facts: SportFacts
                    ) -> tuple[LeagueInfo, Mapping[str, Any], list[Scheduled]]:
    info = await load_owned_league_info(team)
    known = info.espn_team_id
    ask: dict[str, Any] = {} if known is None else {"roster_for": [known], "headers": espn_trim.season_filter(known)}
    payload = await EspnService.fetch_league(info, FINISHED_VIEWS, **ask)
    ours = EspnService.resolve_team(info, payload.get("teams") or [])
    if ask and ours is not None and ours["id"] != known:        # the saved id is of another season's team
        payload = await EspnService.fetch_league(info, FINISHED_VIEWS)
    if ours is None:
        raise BadRequestError("TEAM_NAME_NOT_IN_LEAGUE",
                              f"Team '{info.team_name}' not found in league {info.league_id}")
    return info, payload.get("settings") or {}, scheduled(payload, int(ours["id"]), facts)


async def _season_from_espn(team: OwnedTeamContext, facts: SportFacts) -> PastWeeksData:
    _, _, weeks = await _finished(team, facts)
    scoring = await run_db("past_weeks.scoring", resolve_scoring_for_team, team.team_id)
    return PastWeeksData(team_id=team.team_id, weeks=scheduled_finals(weeks, scoring, facts))


async def _week_from_espn(team: OwnedTeamContext, facts: SportFacts, period: int) -> WeeklyMatchupData:
    info, settings, weeks = await _finished(team, facts)
    found = next((w for w in weeks if w.period == period), None)
    if found is None:
        raise BadRequestError(NOT_FINISHED, f"Week {period} isn't a finished week of this team")
    dates = facts.days(found.start, found.end)
    mine, theirs = int(found.you["teamId"]), int(found.opponent["teamId"])
    by_day = await LineupSnapshotService.rosters_for_matchup_days(
        info, {mine: found.your_name, theirs: found.opponent_name}, dates)
    snaps = {(side, day): snap for day, sides in by_day.items() for side, snap in sides.items()}
    if not snaps:
        raise NotFoundError(NOT_STORED, f"ESPN didn't send week {period}'s lineups")
    week = StoredWeek(period=period, start=found.start, end=found.end, opponent=theirs)

    def build() -> WeeklyMatchupData:
        _, _, days = _on_lineups(team.team_id, mine, week, dates, facts.today(), snaps,
                                 _full_limit(settings, facts, len(dates)))
        return WeeklyMatchupData(sport=facts.sport.key, matchup_period=period, days=days,
                                 final=found.final(resolve_scoring_for_team(team.team_id)))
    return await run_db("past_weeks.week", build)


class PastWeekService:

    @staticmethod
    async def weeks(team: OwnedTeamContext) -> PastWeeksResp:
        """Every finished week of the team's season, oldest first."""
        info = _espn_info(team)
        facts = facts_of(team.league)
        if facts is not BASKETBALL:
            return PastWeeksResp(status=ApiStatus.SUCCESS, message="Past weeks retrieved",
                                 data=await _season_from_espn(team, facts))
        data = await run_db("past_weeks.season", _season, team.team_id, league_ref(info), info,
                            _matchup_periods(team), fantasy_today())
        return PastWeeksResp(status=ApiStatus.SUCCESS, message="Past weeks retrieved", data=data)

    @staticmethod
    async def week(team: OwnedTeamContext, period: int) -> WeeklyMatchupResp:
        """One finished week, on the lineups that counted."""
        info = _espn_info(team)
        facts = facts_of(team.league)
        if facts is not BASKETBALL:
            return WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="Past week retrieved",
                                     data=await _week_from_espn(team, facts, period))
        data = await run_db("past_weeks.week", _finished_week, team.team_id, league_ref(info), info,
                            _matchup_periods(team), period, fantasy_today())
        return WeeklyMatchupResp(status=ApiStatus.SUCCESS, message="Past week retrieved", data=data)
