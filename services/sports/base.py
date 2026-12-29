"""What each sport answers (services/sports)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from typing import TYPE_CHECKING, Any, Optional, Protocol

from cv_core.season_calendar import Calendar
from cv_core.sports import Sport

if TYPE_CHECKING:
    from services.scoring.resolver import ResolvedScoring


class GameOn(Protocol):
    """A game as the boards and the days read it: `nba.games` rows are this as they stand."""

    home_team_id: Any
    away_team_id: Any
    game_date: Any                  # its own date, which in football isn't its lineup day
    start_time_et: Any
    status: Any                     # scheduled, in_progress, final


#: A roster player -> our id for him
Resolve = Callable[[Any], Optional[int]]


class SportFacts(ABC):
    sport: Sport

    # ---- lineup days ---------------------------------------------------------

    @property
    def calendar(self) -> Calendar:
        """The season's under way."""
        return self.sport.calendar()

    def today(self) -> date:
        """The lineup day we are in. ESPN's day turns at 3 AM Eastern."""
        return self.sport.today()

    def period_of(self, day: date) -> Optional[int]:
        """ESPN's scoring period of a lineup day; None when it has none for it."""
        return self.calendar.scoring_period(day)

    def day_of(self, period: int) -> date:
        """The lineup day of ESPN's scoring period."""
        return self.calendar.day_of_scoring_period(period)

    def days(self, first: date, last: date) -> list[date]:
        """The lineup days from one day to another."""
        return self.calendar.lineup_days(first, last)

    def day_name(self, day: date) -> str:
        """What a lineup day is called in a row of them."""
        return day.strftime("%a")

    def matchup_dates(self, periods: Optional[dict], matchup_period: int,
                      latest: Optional[int]) -> Optional[tuple[date, date]]:
        """A matchup's first and last days, from the league's `matchupPeriods`."""
        return self.calendar.matchup_dates(periods, matchup_period, latest)

    def week_of(self, day: date) -> Optional[dict]:
        """The calendar's week a day is in: its `matchup_number`, `start_date` and `end_date`."""
        return self.calendar.week_containing(day)

    def games_left(self, team: str, span: Optional[tuple[date, date]], *, under_way: bool) -> int:
        """How many games a team has left in a matchup's days, from today where it is under way."""
        if span is None:
            return 0
        first = max(span[0], self.today()) if under_way else span[0]
        return self.calendar.games_between(team, first, span[1])

    # ---- what ESPN's read of a league says of a day ------------------------------------------

    def lines_of(self, player: Mapping[str, Any]) -> dict[str, dict[str, float]]:
        """A rostered player's line by lineup day (ISO), from ESPN's `player`; none where it isn't read there."""
        return {}

    def settled(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        """A side's points in the matchup before the scoring period under way, from ESPN's schedule;
        None where only our own morning snapshot says it."""
        return None

    def seats(self, slots: Sequence[str]) -> list[str]:
        """A player's slots, by name, as the lineup generators and pickers list them: those that score."""
        starting = {s.name for s in self.sport.slots if s.kind == "start"}
        return [name for name in slots if name in starting]

    # ---- the sport's own tables; each reads the database, so run it through run_db -------------

    @abstractmethod
    def games(self, days: Sequence[date]) -> dict[date, list[GameOn]]:
        """The games of these lineup days."""

    def games_on(self, day: date) -> list[GameOn]:
        return self.games([day]).get(day, [])

    @abstractmethod
    def resolver(self, roster: Iterable[Any]) -> Resolve:
        """Our ids for the players of a roster, by ESPN's id or by name."""

    @abstractmethod
    def player_ids(self, espn_ids: list[int]) -> dict[int, int]:
        """ESPN's id -> ours."""

    @abstractmethod
    def box_scores(self, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], Any]:
        """What players did on days played or on, by (our id, lineup day)."""

    def sent(self, roster: Iterable[Any]) -> dict[tuple[int, date], Any]:
        """The same, of what the provider's own read of the league said its players did. It comes
        before what is stored."""
        return {}

    @abstractmethod
    def live_rows(self, roster: Iterable[Any], day: date) -> dict[int, Any]:
        """The live line of each of these players on a day, by the provider's id for him: a row with
        `game_status` (1 to come, 2 on, 3 final), `period`, `game_clock` and `last_updated`."""

    # ---- a row of `box_scores` ------------------------------------------------

    @abstractmethod
    def points(self, row: Any, scoring: ResolvedScoring, position: Optional[str]) -> float:
        """What the row is worth in a league."""

    @abstractmethod
    def columns(self, row: Any) -> Mapping[str, Any]:
        """The row's stats as the fields of a player's day on the wire (schemas/matchup.py)."""

    @abstractmethod
    def live_columns(self, row: Any) -> Mapping[str, Any]:
        """The same as the fields of a player's live line (PlayerLiveStats)."""
