"""What a league allows a side to use of a stat in a matchup, and what it asks for: a baseball league's starts
and innings.

- **The most** (`rosterSettings.lineupSlotStatLimits`, so much for each day of the matchup: 12 starts in a
  week). A day that begins with fewer used counts whole, even where it goes over, and from the next day on a
  start counts nothing. Relief counts all the same.
- **The least** (`scoringSettings.statQualificationMinimum`, in outs, for the whole matchup). A side of a
  category league that ends short of it loses the categories of that kind of player.

ESPN's count of what a side has used is as its night settled it, so today's is added from the lineup. Both are
of head-to-head leagues only. The features service's `fantasy/src/limits.rs` decides what they are best used on.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from typestry import features

from cv_core.sports import Sport
from schemas.matchup import CategoryTeamScore, MatchupLimit, MatchupMinimum, StatUse
from services.scoring.models import CategoryTeamScoreData, Line
from services.scoring.resolver import ResolvedScoring
from services.sports import SportFacts, facts_of


@dataclass(frozen=True)
class Most:
    stat: str
    per_day: float
    slot: str                       # ESPN's key of it in a side's `statBySlot`

    def over(self, days: int) -> float:
        """For a matchup of this many days: 12 of 1.7142857."""
        return round(self.per_day * days, 4)

    def used(self, side: Optional[Mapping[str, Any]]) -> float:
        """What a side of ESPN's schedule has used, up to the day under way."""
        found = (((side or {}).get("cumulativeScore") or {}).get("statBySlot") or {}).get(self.slot) or {}
        return float(found.get("value") or 0.0)


@dataclass(frozen=True)
class Least:
    stat: str
    amount: float


def _stat(sport: Sport, stat_id: Any) -> Optional[str]:
    parts = sport.espn_stats.get(int(stat_id)) if stat_id is not None else None
    return parts[0][0] if parts is not None and len(parts) == 1 else None


def _head_to_head(settings: Mapping[str, Any]) -> bool:
    return str((settings.get("scoringSettings") or {}).get("scoringType") or "").startswith("H2H")


def most_of(settings: Optional[Mapping[str, Any]], sport: Sport) -> Optional[Most]:
    """The league's limit, off ESPN's settings or those stored of it (`usr.leagues.raw_settings`)."""
    if not settings or not sport.player_kinds or not _head_to_head(settings):
        return None
    limits = (settings.get("rosterSettings") or {}).get("lineupSlotStatLimits") or {}
    for slot, limit in limits.items():
        stat, amount = _stat(sport, limit.get("statId")), float(limit.get("limitValue") or 0)
        if stat is not None and amount > 0:
            return Most(stat, amount, str(slot))
    return None


def least_of(settings: Optional[Mapping[str, Any]], sport: Sport) -> Optional[Least]:
    if not settings or not sport.player_kinds or not _head_to_head(settings):
        return None
    least = (settings.get("scoringSettings") or {}).get("statQualificationMinimum") or {}
    stat, amount = _stat(sport, least.get("statId")), float(least.get("limitValue") or 0)
    return Least(stat, amount) if stat is not None and amount > 0 else None


def matchup_on(facts: SportFacts, periods: Optional[Mapping[str, Any]], day: date) -> Optional[tuple[int, date, date]]:
    """The league's matchup a day is in, and its first and last days."""
    for period in periods or {}:
        span = facts.matchup_dates(dict(periods or {}), int(period), None)
        if span is not None and span[0] <= day <= span[1]:
            return int(period), *span
    return None


def used_in(lines: Iterable[Line], stat: str) -> float:
    """What these lines, each of them what counts in its slot, use of a limited stat."""
    return sum(line.get(stat) for line in lines)


def used_today(facts: SportFacts, roster: Iterable[Any], today: date, stat: str) -> float:
    """What a side has used of it today, by what ESPN's read says its players did in the slots they are in."""
    slots = facts.sport.slot_ids
    rows = ((p._sent.get(today), slots.get(p.lineup_slot)) for p in roster)
    return used_in((facts.line(facts.counted(row, slot)) for row, slot in rows
                    if row is not None and slot in facts.sport.active_slot_ids), stat)


def so_far(score: Optional[CategoryTeamScore | CategoryTeamScoreData], stat: str) -> float:
    """What a side of a category matchup has of a stat: among the parts of its rates, as a game under way
    moves them, else in what ESPN sent."""
    if score is None:
        return 0.0
    return float((score.raw or {}).get(stat) or score.totals.get(stat) or 0.0)


def matchup_limit(most: Most, sport: Sport, days: int, sides: Sequence[Optional[Mapping[str, Any]]],
                  today: Sequence[float]) -> MatchupLimit:
    """Yours and the opponent's, from the two sides of ESPN's schedule and what each has used today."""
    you, opponent = (StatUse(before=most.used(side), today=now) for side, now in zip(sides, today))
    return MatchupLimit(stat=most.stat, label=sport.stats[most.stat].label, most=most.over(days),
                        you=you, opponent=opponent)


def matchup_minimum(least: Least, scoring: ResolvedScoring, so_far: Sequence[float]) -> Optional[MatchupMinimum]:
    """None outside a category league: a points league asks for no least."""
    if scoring.categories is None:
        return None
    sport = scoring.sport
    kind = next(stats for stats in sport.stats_of_kind.values() if least.stat in stats)
    return MatchupMinimum(stat=least.stat, label=sport.stats[least.stat].label, least=least.amount,
                          you=so_far[0], opponent=so_far[1],
                          loses=[key for key in scoring.categories.keys if key in kind])


# ------------------------------- as the features service takes them ------------------------------- #


def _limit(limit: MatchupLimit, use: StatUse) -> features.StatLimit:
    return {"stat": limit.stat, "most": limit.most, "before": use.before, "today": use.today}


def both_sides(limit: Optional[MatchupLimit]) -> Optional[list[features.StatLimit]]:
    return None if limit is None else [_limit(limit, limit.you), _limit(limit, limit.opponent)]


def board_limit(state: Any) -> Optional[features.LimitAhead]:
    """A team's limit as its board has it (`LineupState.limit`)."""
    limit = getattr(state, "limit", None)
    return None if limit is None else {
        "limit": {"stat": limit.stat, "most": limit.most, "before": limit.before, "today": limit.today},
        "last_day": limit.last_day.isoformat()}


def staff(state: Any) -> list[features.StaffIn]:
    """Whose starts a team's limit is kept for: everybody on its board, and whether his game has begun."""
    ids = facts_of(state).player_ids([p.player_id for p in state.players])
    return [{"nba_id": ids[p.player_id], "begun": bool(p.game_started)} for p in state.players if p.player_id in ids]


def minimum(least: Optional[MatchupMinimum]) -> Optional[features.StatMinimum]:
    return None if least is None else {"stat": least.stat, "least": least.least,
                                       "so_far": [least.you, least.opponent], "loses": list(least.loses)}
