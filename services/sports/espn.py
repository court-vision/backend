"""What the sports whose facts all come from ESPN have in common: football and baseball.

A player's id is ESPN's own. His line is a map by our stat keys, and so is what a screen is sent of it. A read of a
league says by itself what its players did and what each side has scored by lineup day, so what is stored of a game
under way is only needed for the players ESPN sent no line of.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any, ClassVar, Optional

from services.scoring.models import Counts, Line
from services.sports.base import Known, Resolve, SportFacts

if TYPE_CHECKING:
    from services.scoring.resolver import ResolvedScoring

TO_COME, ON, FINAL = 1, 2, 3
STATUS = {TO_COME: "scheduled", ON: "in_progress", FINAL: "final"}


@dataclass(frozen=True)
class ProGame:
    """A game of the league the sport is played in."""

    home_team_id: str
    away_team_id: str
    game_date: date                 # the day it starts on, Eastern
    start_time_et: Optional[time]
    status: str
    game_status: int                # the same by its number, as a live line has it
    period: Optional[int] = None
    clock: Optional[str] = None
    starts_at: Optional[datetime] = None
    meetings: int = 1               # how many games these two play that day
    id: Optional[int] = None        # in the sport's own table


@dataclass(frozen=True)
class StatRow:
    """What a player did on a lineup day, by our stat keys, and how his game stands."""

    player_id: int
    line: Mapping[str, float] = field(default_factory=dict)
    official: Optional[float] = None        # his points as ESPN counted them in this league
    game_status: int = TO_COME
    period: Optional[int] = None
    game_clock: Optional[str] = None
    last_updated: Optional[datetime] = None

    def __add__(self, other: StatRow) -> StatRow:
        """Two games of a day as one."""
        line = {key: self.line.get(key, 0.0) + other.line.get(key, 0.0) for key in {**self.line, **other.line}}
        both = self.official is not None and other.official is not None
        return replace(self, line=line, official=self.official + other.official if both else None)


class EspnSport(SportFacts):
    score_views = ("mMatchupScore",)
    #: ESPN's statSplitTypeId of what happened in a scoring period: 1 a week, 5 a game of a day.
    split: ClassVar[int]

    # ---- what ESPN's read of a league says of a day ------------------------------------------

    def sent_by(self, player: Mapping[str, Any]) -> dict[date, Any]:
        """ESPN sends what every rostered player did with the league, and it moves with the games:
        `statSourceId` 0 is what happened, `appliedTotal` its points there. A game he sat out has no stats."""
        out: dict[date, Any] = {}
        for s in player.get("stats") or ():
            if (s.get("statSourceId") == 0 and s.get("statSplitTypeId") == self.split and s.get("scoringPeriodId")
                    and s.get("stats") and s.get("seasonId") in (None, int(self.calendar.season))):
                day = self.day_of(int(s["scoringPeriodId"]))
                row = StatRow(int(player["id"]), self.sport.espn_line(s["stats"]), s.get("appliedTotal"))
                out[day] = out[day] + row if day in out else row
        return out

    def settled(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        if period is None:
            return None
        by_period = side.get("pointsByScoringPeriod") or {}
        return round(sum(float(points or 0) for p, points in by_period.items() if int(p) < period), 2)

    def scored(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        by_period = side.get("pointsByScoringPeriod") or {}
        return round(float(by_period.get(str(period)) or 0), 2)

    def work_left(self, roster: Iterable[Any], day: date, live: Mapping[int, Any]) -> dict[int, float]:
        shares = self.shares_left(day) or {}
        return {p.player_id: shares[p.team] for p in roster if p.team in shares}

    # ---- players -----------------------------------------------------------------------------

    @abstractmethod
    def _players(self) -> Any:
        """The sport's own table of them."""

    def _names(self, ids: Sequence[int]) -> dict[int, str]:
        """The names of the players we know."""
        table = self._players()
        return dict(table.select(table.id, table.name).where(table.id.in_(list(ids))).tuples())

    def resolver(self, roster: Iterable[Any]) -> Resolve:
        return lambda player: player.player_id

    def player_ids(self, espn_ids: list[int]) -> dict[int, int]:
        return {i: i for i in espn_ids}

    def named(self, espn_ids: Sequence[int]) -> dict[int, tuple[Optional[int], str]]:
        return {i: (i, name) for i, name in self._names(espn_ids).items()} if espn_ids else {}

    def known(self, *, player_id: Optional[int] = None, espn_id: Optional[int] = None,
              name: Optional[str] = None) -> Optional[Known]:
        """One whom ESPN names is known by that alone, whether or not our table has him yet."""
        from cv_core.transformers import normalize_name

        wanted = player_id if player_id is not None else espn_id
        if wanted is None and name:
            wanted = self.ids_of((), [normalize_name(name)])[1].get(normalize_name(name))
        his = self._names([wanted]).get(wanted) if wanted is not None else None
        return Known(wanted, wanted, his) if wanted is not None and (his is not None or espn_id is not None) else None

    def ids_of(self, espn_ids: Collection[int], names: Collection[str]) -> tuple[dict[int, int], dict[str, int]]:
        """Of two with one name, the one who is on a team."""
        table = self._players()
        teams: dict[str, dict[int, Optional[str]]] = {}
        for name, player_id, team in (table.select(table.name_normalized, table.id, table.team)
                                      .where(table.name_normalized.in_(list(names))).tuples() if names else ()):
            teams.setdefault(name, {})[player_id] = team
        alone = {name: [i for i, team in ids.items() if team or len(ids) == 1] for name, ids in teams.items()}
        return {i: i for i in espn_ids}, {name: ids[0] for name, ids in alone.items() if len(ids) == 1}

    def positions(self, ids: Collection[int]) -> dict[int, str]:
        table = self._players()
        return dict(table.select(table.id, table.position).where(table.id.in_(list(ids))).tuples()) if ids else {}

    # ---- a row -------------------------------------------------------------------------------

    def counted(self, row: Any, slot_id: Optional[int]) -> Any:
        """ESPN's own points are of the whole row, so they stand only where all of it counts."""
        line = self.sport.counted(row.line, slot_id)
        return row if len(line) == len(row.line) else replace(row, line=line, official=None)

    def points(self, row: Any, scoring: ResolvedScoring, position: Optional[str]) -> float:
        """ESPN's own count where it sent one. Ours is near it: a league can pay for what a line doesn't
        hold, such as the yards of a field goal."""
        return round(row.official if row.official is not None else scoring.points.points(row.line, position), 2)

    def line(self, row: Any) -> Line:
        return Counts(row.line)

    def columns(self, row: Any) -> Mapping[str, Any]:
        return {"stats": dict(row.line)}

    def live_columns(self, row: Any) -> Mapping[str, Any]:
        return {"stats": dict(row.line)}
