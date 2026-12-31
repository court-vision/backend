"""
Points left on the bench: for every finished day the stored lineups hold, what the
team's starters scored, what its best lineup would have scored with the same roster
in hindsight, and who sat while scoring more.

Read from league.lineup_snapshots (data-platform `lineup_snapshots`, every finished
ESPN day of every team in a saved team's league): each player's slot that day, the
slots he could fill, and ESPN's own points for him that day under the league's
scoring (`applied_total`, None when he had no game). So nothing is re-scored here:
a day's counted points are ESPN's, and its best lineup is the same players seated
for the most points (`stream_planner.best_lineup`, the stream lane's exact solver).

Rules of the hindsight lineup:
- Only the day's starters and bench are seated; IR stays out (moving him in would
  have needed a roster spot the day didn't have).
- The league's lineup slots (usr.leagues.roster_slots); a league whose settings
  never synced falls back to the most players each slot held on any stored day.
- A player who scored nothing or less is never seated: an empty slot beats him.
- Game times are ignored: a bench player whose game started before a starter's
  counts as if the swap could still be made. It is hindsight, not a missed move.

Points leagues only: in a categories league ESPN stores no points for a player's
day, and "the best lineup" has no single number to maximize. ESPN teams only, as
the stored lineups.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Optional, Sequence

from services.leagues.owned_teams import OwnedTeamContext
from cv_core.errors import BadRequestError, NotFoundError
from db.base import run_db
from cv_core.db.models.lineup_snapshots import LineupSnapshot as SnapshotRow, LineupSnapshotPlayer as SnapshotPlayerRow
from schemas.common import FantasyProvider, LeagueInfo
from services.leagues.lineup_planner import ACTIVE_SLOT_IDS, IR_SLOT_ID
from services.leagues.lineup_read_service import slot_counts_from_names
from services.leagues.lineup_snapshot_service import LeagueRef, _league_rows, league_ref, public_league_info, slot_name
from services.desks.past_week_service import NOT_KEPT, NOT_STORED, TeamDay, _own_id, stored_weeks
from services.leagues.providers.identity import nba_ids_by_espn_id
from services.numbers.stream_planner import EPS, DayPlayer, best_lineup

CATEGORIES = "BENCH_POINTS_CATEGORIES"
POINTS_ONLY = "Points left on the bench is for points leagues only: ESPN stores no points for a player's day in this league"


@dataclass(frozen=True)
class Seat:
    """One rostered player on one stored day."""
    espn_id: int
    name: str
    slot_id: int
    eligible: frozenset[int]          # the active slots he could fill that day
    points: Optional[float]           # ESPN's points for him that day; None = no game


@dataclass(frozen=True)
class DayBench:
    day: date
    counted: float                    # the starters' points, as ESPN counted them
    best: float                       # the same roster seated for the most points
    should_have_started: tuple[Seat, ...] = ()   # sat on the bench, in the best lineup
    started_instead: tuple[Seat, ...] = ()       # started, played, and out of the best lineup

    @property
    def left(self) -> float:
        return max(0.0, self.best - self.counted)


@dataclass
class WeekBench:
    period: int
    start: date
    end: date
    days: list[DayBench] = field(default_factory=list)

    @property
    def counted(self) -> float:
        return sum(d.counted for d in self.days)

    @property
    def best(self) -> float:
        return sum(d.best for d in self.days)

    @property
    def left(self) -> float:
        return sum(d.left for d in self.days)


# ------------------------------- pure ------------------------------- #


def day_slot_counts(slot_counts: Mapping[int, int], seats: Iterable[Seat]) -> dict[int, int]:
    """The day's active slots: the league's, widened to what the day itself shows (a slot that
    held more players than the settings name, as after a settings change)."""
    held: dict[int, int] = defaultdict(int)
    for s in seats:
        if s.slot_id in ACTIVE_SLOT_IDS:
            held[s.slot_id] += 1
    counts = {slot: max(int(slot_counts.get(slot, 0) or 0), held.get(slot, 0)) for slot in ACTIVE_SLOT_IDS}
    return {slot: n for slot, n in counts.items() if n > 0}


def inferred_slot_counts(days: Iterable[Sequence[Seat]]) -> dict[int, int]:
    """With no league settings: the most players each active slot held on any stored day."""
    most: dict[int, int] = {}
    for seats in days:
        for slot, n in day_slot_counts({}, seats).items():
            most[slot] = max(most.get(slot, 0), n)
    return most


def day_bench(day: date, seats: Sequence[Seat], slot_counts: Mapping[int, int]) -> DayBench:
    pool = [s for s in seats if s.slot_id != IR_SLOT_ID]
    started = {s.espn_id for s in pool if s.slot_id in ACTIVE_SLOT_IDS}
    counted = sum(s.points or 0.0 for s in pool if s.slot_id in ACTIVE_SLOT_IDS)
    best, seated = best_lineup(
        [DayPlayer(s.espn_id, s.points or 0.0, s.eligible) for s in pool],
        day_slot_counts(slot_counts, pool), prefer=started,
    )
    best = max(best, counted)   # never below what counted, whatever a stored slot says
    if best - counted <= EPS:
        return DayBench(day=day, counted=round(counted, 2), best=round(counted, 2))
    by_points = sorted(pool, key=lambda s: (-(s.points or 0.0), s.name))
    return DayBench(
        day=day, counted=round(counted, 2), best=round(best, 2),
        should_have_started=tuple(s for s in by_points if s.espn_id in seated and s.espn_id not in started),
        started_instead=tuple(s for s in by_points
                              if s.espn_id in started and s.espn_id not in seated and s.points is not None),
    )


def weeks_of(days: Mapping[date, Sequence[Seat]], team_days: list[TeamDay], slot_counts: Mapping[int, int],
             matchup_periods: Optional[dict]) -> list[WeekBench]:
    """Every stored day's bench, grouped into the team's matchup weeks, oldest first."""
    out = []
    for week in stored_weeks(team_days, matchup_periods):
        bench = WeekBench(period=week.period, start=week.start, end=week.end)
        bench.days = [day_bench(d, days[d], slot_counts) for d in sorted(week.own) if d in days]
        out.append(bench)
    return out


# ------------------------------- DB (sync; call through run_db) ------------------------------- #


def _stored_days(ref: LeagueRef, own_id: int) -> tuple[list[TeamDay], dict[date, list[Seat]], dict[int, int]]:
    """The team's stored days, every player on each, and NBA ids for the players."""
    headers = list(
        SnapshotRow.select().where(_league_rows(ref) & (SnapshotRow.provider_team_id == own_id))
        .order_by(SnapshotRow.nba_date)
    )
    team_days = [
        TeamDay(team_id=h.provider_team_id, team_name=h.team_name, day=h.nba_date, period=h.matchup_period_id,
                opponent=h.opponent_provider_team_id,
                applied=float(h.applied_stat_total) if h.applied_stat_total is not None else None)
        for h in headers
    ]
    seats: dict[date, list[Seat]] = {h.nba_date: [] for h in headers}
    if headers:
        # One statement, joined on the header, so a day recaptured (delete, insert) between the two
        # reads still comes back whole: rows are keyed by date, never by the header ids read above.
        rows = (
            SnapshotPlayerRow.select(SnapshotPlayerRow, SnapshotRow.nba_date)
            .join(SnapshotRow)
            .where(_league_rows(ref) & (SnapshotRow.provider_team_id == own_id))
        )
        for row in rows:
            seats.setdefault(row.snapshot.nba_date, []).append(Seat(
                espn_id=int(row.player_id), name=row.player_name, slot_id=int(row.lineup_slot_id),
                eligible=frozenset(int(s) for s in (row.eligible_slot_ids or []) if int(s) in ACTIVE_SLOT_IDS),
                points=float(row.applied_total) if row.applied_total is not None else None,
            ))
    nba_ids = nba_ids_by_espn_id(sorted({s.espn_id for day in seats.values() for s in day}))
    return team_days, seats, nba_ids


@dataclass(frozen=True)
class BenchSeason:
    weeks: list[WeekBench]
    nba_ids: dict[int, int]
    slots_from_settings: bool


def _league_scores_points(team_id: int) -> bool:
    """Whether the team's league itself is a points league. Its stored format, never the team's
    scoring preview: a preview changes how Court Vision shows the team, not what ESPN stores, and
    ESPN stores no points for a player's day in a categories or roto league. A league whose
    settings never synced is taken at its word below (the stored days must carry points)."""
    from cv_core.db.models.teams import Team

    team = Team.get_or_none(Team.team_id == team_id)
    league = team.league if (team is not None and team.league_id is not None) else None
    return league is None or league.scoring_type not in ("categories", "roto")


def _season(team_id: int, ref: LeagueRef, info: LeagueInfo, roster_slots: Optional[Mapping[str, int]],
            matchup_periods: Optional[dict]) -> BenchSeason:
    if not _league_scores_points(team_id):
        raise BadRequestError(CATEGORIES, POINTS_ONLY)
    own_id = _own_id(ref, info)
    if own_id is None:
        raise NotFoundError(NOT_STORED, "No lineup of this team is stored yet")
    team_days, seats, nba_ids = _stored_days(ref, own_id)
    if seats and all(s.points is None for day in seats.values() for s in day):
        # Not one stored line with points: ESPN keeps none for this league, whatever its settings say
        raise BadRequestError(CATEGORIES, POINTS_ONLY)
    named = slot_counts_from_names(roster_slots)
    counts = named or inferred_slot_counts(seats.values())
    return BenchSeason(weeks=weeks_of(seats, team_days, counts, matchup_periods), nba_ids=nba_ids,
                       slots_from_settings=bool(named))


async def bench_season(team: OwnedTeamContext) -> BenchSeason:
    """Every stored day of the team's season, by week. ESPN points leagues only."""
    info = public_league_info(team)
    if info.provider != FantasyProvider.ESPN:
        raise NotFoundError(NOT_KEPT, "Past lineups are kept for ESPN teams only")
    league = team.league
    return await run_db(
        "bench_points.season", _season, team.team_id, league_ref(info), info,
        dict(getattr(league, "roster_slots", None) or {}) if league is not None else None,
        dict(getattr(league, "matchup_periods", None) or {}) if league is not None else None,
    )


def seat_view(seat: Seat, nba_ids: Mapping[int, int]) -> dict[str, Any]:
    """A player on a day, without his ESPN id."""
    return {"player_id": nba_ids.get(seat.espn_id), "name": seat.name, "points": seat.points,
            "slot": slot_name(seat.slot_id)}
