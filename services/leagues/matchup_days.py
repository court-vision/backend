"""
Shared building blocks for daily / weekly matchup breakdowns.

Extracted from matchup_service so the daily and weekly endpoints build days the
same way (they used to carry verbatim copies), and so team totals go through the
league's scoring strategy: per-player fpts use the league's point weights, and
category leagues get per-category day totals plus a comparison.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable, Collection, Iterable, Optional, Sequence

from schemas.matchup import (
    CategoryComparison,
    CategoryScoreItem,
    DailyMatchupData,
    DailyMatchupFuturePlayer,
    DailyMatchupPlayerStats,
    DailyMatchupTeam,
    MatchupData,
    MatchupLimit,
    RosterSource,
)
from cv_core.nba_calendar import EASTERN, nba_date_et
from cv_core import schedule_service
from cv_core.sports import NBA, Sport
from services.scoring.limits import used_in
from services.scoring.models import CategoryComparisonData, Counts, Line, StatLine
from services.scoring.resolver import ResolvedScoring
from services.sports import SportFacts, facts_for, facts_of
from services.sports.basketball import STAT_FIELDS
from cv_core.espn_vocab import BENCH_SLOT_ID  # noqa: F401  (team_overview imports it here)



@dataclass(frozen=True)
class RosterSide:
    """One team's roster for a past day and where it came from.

    `players` None means the team's current roster stands in (the old
    behaviour); a snapshot or provider-history roster carries each player's
    `lineup_slot_id`, which is what lets the day total count starters only.
    """

    players: Optional[list[Any]] = None
    source: RosterSource = "current"
    captured_at: Optional[str] = None

    @property
    def dated(self) -> bool:
        return self.players is not None and self.source != "current"


@dataclass(frozen=True)
class DayRosters:
    your: RosterSide = RosterSide()
    opp: RosterSide = RosterSide()


def counts_for_the_day(p: Any, sport: Sport = NBA) -> bool:
    """A player whose slot that day was not bench or IR (slot unknown counts)."""
    slot_id = getattr(p, "lineup_slot_id", None)
    return slot_id is None or slot_id not in (sport.bench_slot_id, sport.ir_slot_id)


def nba_today() -> date:
    """NBA date convention: before 6 AM ET counts as the previous day."""
    return nba_date_et()


def fantasy_today() -> date:
    """ESPN's fantasy day: before 3 AM ET counts as the previous day.

    The day a lineup belongs to. ESPN rolls its day at 3 AM ET
    (`schedule_service.get_nba_today`); from then on the previous day's lineup
    is history (a lineup snapshot, or ESPN's per-day history) and the current
    roster is already the next day's. `nba_today` is the game date, which stays
    on last night until 6 AM ET. The two rules disagree for three hours a night
    on purpose and must not be merged: this one answers "is that day's lineup
    final", that one "which night's box scores are these".
    """
    return schedule_service.get_nba_today()


def matchup_today(md: Any, fallback: Callable[[], date] = fantasy_today) -> date:
    """The day a matchup read calls today: ESPN's own current day when it said.

    ESPN's `latestScoringPeriod` (`md.scoring_period_id`, source "provider") is
    the day its lineup board is on, so a week built on it never names a
    different today than the board does: from ESPN's 3 AM ET rollover the day
    just played is past, even before the 6 AM game-date turn, and while ESPN's
    batch runs late the day stays today. Without a provider day (Yahoo, the
    preseason's 0) it is `fallback`, the 3 AM fantasy day.
    """
    period = getattr(md, "scoring_period_id", None)
    if getattr(md, "scoring_period_source", None) == "provider" and period is not None and period >= 1:
        try:
            return facts_of(md).day_of(period)
        except Exception:  # no calendar for the season: the clock rule still answers
            pass
    return fallback()


def index_games(games: Iterable[Any]) -> tuple[set[str], dict[str, Any]]:
    """The teams that play, and each one's game: its first, where it has two in a day."""
    teams_playing: set[str] = set()
    team_game_map: dict[str, Any] = {}
    for game in games:
        for team in (game.home_team_id, game.away_team_id):
            teams_playing.add(team)
            team_game_map.setdefault(team, game)
    return teams_playing, team_game_map


def opponent_of(team: str, game: Any) -> str:
    """Whom a team plays: "vs LAL", "@ BOS", and "vs BOS x2" when they play twice that day."""
    twice = f" x{game.meetings}" if getattr(game, "meetings", 1) > 1 else ""
    return (f"vs {game.away_team_id}" if game.home_team_id == team else f"@ {game.home_team_id}") + twice


def game_words(team: str, team_game_map: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Whom a team plays on the day (`opponent_of`) and when it starts ("19:30", ET); None and None on a day off."""
    game = team_game_map.get(team)
    if game is None:
        return None, None
    return opponent_of(team, game), str(game.start_time_et) if game.start_time_et else None


def score_stat_row(row: Any, scoring: ResolvedScoring, position: Optional[str] = None) -> float:
    """What one stat row is worth in the league, to a player at `position` where that counts."""
    return facts_for(scoring.sport).points(row, scoring, position)


def game_date(team: str, team_game_map: dict[str, Any], day: Optional[date]) -> Optional[str]:
    """The date of a team's game, when it isn't the lineup day it counts in (a football week's Sunday)."""
    game = team_game_map.get(team)
    on = getattr(game, "game_date", None)
    return on.isoformat() if on is not None and day is not None and on != day else None


def starts_at(game: Any, day: date) -> Optional[datetime]:
    """When a game of a lineup day starts, Eastern; None when it isn't said."""
    if not game.start_time_et:
        return None
    return EASTERN.localize(datetime.combine(getattr(game, "game_date", None) or day, game.start_time_et))


def build_past_roster(roster: Iterable[Any], resolve: Callable[[Any], Optional[int]], team_game_map: dict[str, Any],
                      nba_id_to_stats: dict[int, Any], scoring: ResolvedScoring, *,
                      with_slots: bool = False, day: Optional[date] = None, starters: Collection[int] = (),
                      used_up: Optional[str] = None) -> list[DailyMatchupPlayerStats]:
    """Box scores for a roster on a past day, or today: until a game is stored, whom he plays and when.

    `with_slots` is for a roster that is really that day's (a snapshot or
    ESPN's history): each player's slot comes through and the rows sit in
    lineup order — starters by slot, then bench, then IR, fpts desc within a
    slot. Today's roster standing in for a past day never carries slots.
    `starters` are those named to start a game that day, and `used_up` the stat the
    league counts no more of from that day on (`services.scoring.limits`).
    """
    facts = facts_for(scoring.sport)
    order = {slot.id: i for i, slot in enumerate(scoring.sport.slots)}
    slot_ids: dict[Optional[str], int] = dict(scoring.sport.slot_ids)
    result: list[DailyMatchupPlayerStats] = []
    for p in roster:
        nba_id = resolve(p)
        stats = nba_id_to_stats.get(nba_id) if nba_id else None
        slot_id = getattr(p, "lineup_slot_id", slot_ids.get(getattr(p, "lineup_slot", None))) if with_slots else None
        if stats:       # what of it counts in the slot he had, or has now where that day's isn't known
            stats = facts.counted(stats, slot_id if with_slots else slot_ids.get(getattr(p, "lineup_slot", None)))
        opponent, game_time = game_words(p.team, team_game_map)
        columns = facts.columns(stats) if stats else {}
        result.append(DailyMatchupPlayerStats(
            player_id=p.player_id,
            name=p.name,
            team=p.team,
            position=p.position,
            nba_player_id=nba_id,
            had_game=p.team in team_game_map,
            opponent=opponent,
            game_time_et=game_time,
            game_date=game_date(p.team, team_game_map, day),
            lineup_slot=getattr(p, "lineup_slot", None) if with_slots else None,
            lineup_slot_id=slot_id,
            injury_status=getattr(p, "injury_status", None) if with_slots else None,
            fpts=facts.points(stats, scoring, p.position) if stats else None,
            starts=nba_id in starters,
            over_limit=used_up is not None and bool((columns.get("stats") or {}).get(used_up)),
            **columns,
        ))
    if with_slots:
        result.sort(key=lambda x: (order.get(x.lineup_slot_id, 99), -(x.fpts or 0), x.name))
    else:
        # Players with stats first (by fpts desc), then had a game but no stats, then no game
        result.sort(key=lambda x: (0 if x.fpts is not None else (1 if x.had_game else 2), -(x.fpts or 0)))
    return result


def build_future_roster(roster: Iterable[Any], team_game_map: dict[str, Any],
                        resolve: Callable[[Any], Optional[int]], day: Optional[date] = None,
                        starters: Collection[int] = ()) -> list[DailyMatchupFuturePlayer]:
    result: list[DailyMatchupFuturePlayer] = []
    for p in roster:
        opponent, game_time = game_words(p.team, team_game_map)
        nba_id = resolve(p)
        result.append(DailyMatchupFuturePlayer(
            player_id=p.player_id, nba_player_id=nba_id,
            name=p.name, team=p.team, position=p.position,
            has_game=p.team in team_game_map, opponent=opponent, game_time_et=game_time,
            game_date=game_date(p.team, team_game_map, day),
            injured=p.injured, injury_status=p.injury_status, starts=nba_id in starters,
        ))
    result.sort(key=lambda x: (0 if x.has_game else 1, x.name))
    return result


def player_stat_line(p: DailyMatchupPlayerStats) -> Optional[Line]:
    """One player's line for one day: one game, so its double-double and triple-double count too."""
    if p.fpts is None:
        return None
    if p.stats is not None:
        return Counts(p.stats)
    return StatLine.from_dict({k: getattr(p, k) or 0 for k in STAT_FIELDS}).with_game_flags()


def counted_rows(roster: Iterable[DailyMatchupPlayerStats], sport: Sport, *,
                 active_only: bool) -> list[DailyMatchupPlayerStats]:
    """The players whose day counts for the team: with `active_only` those whose slot was not bench or IR,
    and never a start past the league's limit."""
    return [p for p in roster if not p.over_limit and (not active_only or counts_for_the_day(p, sport))]


def team_day_totals(roster: list[DailyMatchupPlayerStats], scoring: ResolvedScoring, *,
                    active_only: bool = False) -> tuple[float, Optional[dict[str, float]]]:
    """The day's fpts and (category leagues) per-category totals.

    `active_only` counts the players whose slot that day was not bench/IR —
    ESPN's own accounting — and is used whenever the roster is really that
    day's. Without slots every rostered player counts, as before.
    """
    counted = counted_rows(roster, scoring.sport, active_only=active_only)
    total = float(sum(p.fpts for p in counted if p.fpts is not None))
    if not scoring.is_categories or scoring.categories is None:
        return total, None
    lines = [line for line in (player_stat_line(p) for p in counted) if line is not None]
    return total, scoring.categories.team_totals(lines)


def limits_used_up(limit: Optional[MatchupLimit], used: Sequence[float]) -> tuple[Optional[str], Optional[str]]:
    """The stat each side's day counts no more of, from what the days before it used of the league's limit."""
    you, opp = (limit.stat if limit is not None and n >= limit.most else None for n in used)
    return you, opp


def used_on(day: DailyMatchupData, stat: str, sport: Sport) -> tuple[float, float]:
    """What each side's day used of a limited stat; none where that day's lineup isn't known."""
    def of(team: DailyMatchupTeam) -> float:
        if team.roster_source == "current":
            return 0.0
        rows = [p for p in team.roster if isinstance(p, DailyMatchupPlayerStats)]
        return sum((p.stats or {}).get(stat, 0.0) for p in counted_rows(rows, sport, active_only=True))

    return of(day.your_team), of(day.opponent_team)


def used_today(facts: SportFacts, roster: Iterable[Any], today: date, stat: str) -> float:
    """What a side has used of it today, by what ESPN's read says its players did in the slots they are in."""
    slots = facts.sport.slot_ids
    rows = ((p._sent.get(today), slots.get(p.lineup_slot)) for p in roster)
    return used_in((facts.line(facts.counted(row, slot)) for row, slot in rows
                    if row is not None and slot in facts.sport.active_slot_ids), stat)


def comparison_to_schema(cmp: CategoryComparisonData) -> CategoryComparison:
    return CategoryComparison(
        items=[CategoryScoreItem(key=i.key, label=i.label, you=i.you, opp=i.opp, winner=i.winner,
                                 higher_is_better=i.higher_is_better, is_rate=i.is_rate) for i in cmp.items],
        wins=cmp.wins, losses=cmp.losses, ties=cmp.ties,
    )


def build_day(md: MatchupData, target_date: date, today: date, period_start: date,
              nba_id_to_stats: dict[int, Any], games_on_date: Iterable[Any],
              resolve: Callable[[Any], Optional[int]], scoring: ResolvedScoring,
              rosters: Optional[DayRosters] = None, starters: Collection[int] = (),
              used_up: tuple[Optional[str], Optional[str]] = (None, None)) -> DailyMatchupData:
    """One lineup day of a matchup: box scores for past/today, schedule for future days.

    `rosters` supplies a past day's real rosters (lineup snapshots or ESPN's
    history) side by side; a side left at its default uses the current roster.
    `starters` and `used_up` (your side's, the opponent's) are `build_past_roster`'s.
    """
    if target_date < today:
        day_type = "past"
    elif target_date == today:
        day_type = "today"
    else:
        day_type = "future"

    _, team_game_map = index_games(games_on_date)
    comparison: Optional[CategoryComparison] = None
    sides = rosters or DayRosters()

    if day_type in ("past", "today"):
        your_players = sides.your.players if sides.your.players is not None else md.your_team.roster
        opp_players = sides.opp.players if sides.opp.players is not None else md.opponent_team.roster
        # Today's roster is in today's slots. Basketball's day has always counted everybody on it, and its desk
        # lays the live read over that
        slotted = day_type == "today" and scoring.sport is not NBA
        your_roster = build_past_roster(your_players, resolve, team_game_map, nba_id_to_stats, scoring,
                                        with_slots=sides.your.dated or slotted, day=target_date, starters=starters,
                                        used_up=used_up[0])
        opp_roster = build_past_roster(opp_players, resolve, team_game_map, nba_id_to_stats, scoring,
                                       with_slots=sides.opp.dated or slotted, day=target_date, starters=starters,
                                       used_up=used_up[1])
        your_total, your_cats = team_day_totals(your_roster, scoring, active_only=sides.your.dated or slotted)
        opp_total, opp_cats = team_day_totals(opp_roster, scoring, active_only=sides.opp.dated or slotted)
        if your_cats is not None and opp_cats is not None and scoring.categories is not None:
            comparison = comparison_to_schema(scoring.categories.compare(your_cats, opp_cats))
        your_team = DailyMatchupTeam(team_name=md.your_team.team_name, team_id=md.your_team.team_id,
                                     total_fpts=your_total, roster=your_roster, categories=your_cats,
                                     roster_source=sides.your.source, lineup_captured_at=sides.your.captured_at)
        opponent_team = DailyMatchupTeam(team_name=md.opponent_team.team_name, team_id=md.opponent_team.team_id,
                                         total_fpts=opp_total, roster=opp_roster, categories=opp_cats,
                                         roster_source=sides.opp.source, lineup_captured_at=sides.opp.captured_at)
    else:
        your_team = DailyMatchupTeam(team_name=md.your_team.team_name, team_id=md.your_team.team_id,
                                     total_fpts=None, roster=build_future_roster(md.your_team.roster, team_game_map, resolve, target_date, starters))
        opponent_team = DailyMatchupTeam(team_name=md.opponent_team.team_name, team_id=md.opponent_team.team_id,
                                         total_fpts=None, roster=build_future_roster(md.opponent_team.roster, team_game_map, resolve, target_date, starters))

    facts = facts_for(scoring.sport)
    return DailyMatchupData(
        date=target_date.isoformat(),
        day_type=day_type,
        day_of_week=facts.day_name(target_date),
        day_index=facts.steps(period_start, target_date),
        matchup_period=md.matchup_period,
        matchup_period_start=md.matchup_period_start,
        matchup_period_end=md.matchup_period_end,
        your_team=your_team,
        opponent_team=opponent_team,
        scoring_format=scoring.format,
        category_comparison=comparison,
    )
