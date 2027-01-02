"""What each sport answers (services/sports)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from typing import TYPE_CHECKING, Any, Literal, Optional, Protocol

from cv_core.season_calendar import Calendar
from cv_core.sports import Sport

if TYPE_CHECKING:
    from services.scoring.models import Line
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


@dataclass(frozen=True)
class Known:
    """Who a player is, by our id for him and by ESPN's."""

    id: int
    espn_id: Optional[int]
    name: Optional[str]


@dataclass(frozen=True)
class Person(Known):
    """A player of a draft board, as he is today."""

    position: Optional[str]             # his first
    slots: tuple[str, ...]              # those he can start in
    team: Optional[str]
    injury: Optional[str]               # the provider's word; None when he is well


@dataclass(frozen=True)
class DraftList:
    """Whom ESPN says to draft as of a day: its ranks, auction values and average picks, by our id for the player, in the
    columns `services.drafts.draft_market` reads."""

    as_of: Optional[date] = None        # the newest day it changed on
    players: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)


class SportFacts(ABC):
    sport: Sport
    #: Whether we hold verdicts of our own on who plays (services/nba/availability_service.py); without
    #: them ESPN's injury word stands.
    verdicts: bool = False
    #: What ESPN is asked for beside a league's own views, for its schedule's live scores.
    score_views: tuple[str, ...] = ()
    #: And beside a team's board, for what the league's limits have left of its matchup.
    lineup_views: tuple[str, ...] = ()
    #: How long after it starts a game nobody has said is over is taken to be.
    surely_over: timedelta = timedelta(hours=3)
    #: The decimals ESPN counts a team's score to, which can decide a matchup.
    score_decimals: int = 1
    #: Where a draft room has its players' seasons from: "sent", the backend sends each one's line (basketball,
    #: `services.drafts.draft_board_service`), or "priced", the features service has them, and is sent ESPN's list and
    #: who the players are (`draft_list`, `draft_people`). None: the sport has no draft rooms.
    draft_seasons: Optional[Literal["sent", "priced"]] = None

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

    def steps(self, first: date, last: date) -> int:
        """How many lineup days on `last` is from `first`; below 0 when it is before it."""
        return len(self.days(first, last)) - 1 if first <= last else 1 - len(self.days(last, first))

    def day_name(self, day: date) -> str:
        """What a lineup day is called in a row of them."""
        return day.strftime("%a")

    def matchup_dates(self, periods: Optional[dict], matchup_period: int,
                      latest: Optional[int]) -> Optional[tuple[date, date]]:
        """A matchup's first and last days, from the league's `matchupPeriods`."""
        return self.calendar.matchup_dates(periods, matchup_period, latest)

    def matchup_on(self, periods: Optional[Mapping[str, Any]], day: date) -> Optional[tuple[int, date, date]]:
        """The league's matchup a day is in, and its first and last days."""
        for period in periods or {}:
            span = self.matchup_dates(dict(periods or {}), int(period), None)
            if span is not None and span[0] <= day <= span[1]:
                return int(period), *span
        return None

    def week_of(self, day: date) -> Optional[dict]:
        """The calendar's week a day is in: its `matchup_number`, `start_date` and `end_date`."""
        return self.calendar.week_containing(day)

    def weeks(self) -> Iterator[dict]:
        """Every week of the calendar, in order."""
        return self.calendar.iter_weeks()

    def streaming_week(self) -> Optional[dict]:
        """The calendar's week a pickup is for: the one under way, or week 1 before the season opens."""
        return self.calendar.streaming_week(self.today())

    def days_left(self, team: str, day: date) -> list[int]:
        """The days of the calendar's week, by their index, a team plays from `day` on."""
        return self.calendar.remaining_game_days(team, day)

    def games_left(self, team: str, span: Optional[tuple[date, date]], *, under_way: bool) -> int:
        """How many games a team has left in a matchup's days, from today where it is under way."""
        if span is None:
            return 0
        first = max(span[0], self.today()) if under_way else span[0]
        return self.calendar.games_between(team, first, span[1])

    # ---- what ESPN's read of a league says of a day ------------------------------------------

    def sent_by(self, player: Mapping[str, Any]) -> dict[date, Any]:
        """What a rostered player did, by lineup day, from ESPN's `player`: rows as `box_scores` has them;
        none where it isn't read there."""
        return {}

    def settled(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        """A side's points in the matchup before the scoring period under way, from ESPN's schedule;
        None where only our own morning snapshot says it."""
        return None

    def scored(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        """A side's points in the scoring period under way, from ESPN's schedule; None where our own
        box scores say it."""
        return None

    def seats(self, slots: Sequence[str]) -> list[str]:
        """A player's slots, by name, as the lineup generators and pickers list them: those that score."""
        starting = {s.name for s in self.sport.slots if s.kind == "start"}
        return [name for name in slots if name in starting]

    def start_slots(self, names: Iterable[str]) -> frozenset[int]:
        """The slots a free agent can start in, by ESPN's ids, from the names his list has (`seats`)."""
        ids = self.sport.slot_ids
        return frozenset(ids[name] for name in names if name in ids) & self.sport.active_slot_ids

    def team_code(self, team: str) -> str:
        """A team's code as `games` has it, from the one ESPN sends with a player."""
        return team

    # ---- the sport's own tables; each reads the database, so run it through run_db -------------

    @abstractmethod
    def games(self, days: Sequence[date]) -> dict[date, list[GameOn]]:
        """The games of these lineup days."""

    def games_on(self, day: date) -> list[GameOn]:
        return self.games([day]).get(day, [])

    def first_start(self, day: date) -> Optional[time]:
        """When the first game of a lineup day starts, Eastern; None with no game, or no time for one."""
        return min((g.start_time_et for g in self.games_on(day) if g.start_time_et is not None), default=None)

    def team_games(self, teams: Sequence[str], days: Sequence[date]) -> list[tuple[date, GameOn]]:
        """The games any of these teams plays on these lineup days, in order."""
        wanted = set(teams)
        return [(day, g) for day, games in sorted(self.games(days).items()) for g in games
                if g.home_team_id in wanted or g.away_team_id in wanted]

    def shares_left(self, day: date) -> Optional[dict[str, float]]:
        """Each team whose game of a lineup day has started -> the share of it still to play; None where
        that can't be told."""
        return None

    def starters(self, days: Sequence[date]) -> dict[date, set[int]]:
        """Who is named to start a game of these lineup days, by our id: baseball's pitchers."""
        return {}

    @abstractmethod
    def resolver(self, roster: Iterable[Any]) -> Resolve:
        """Our ids for the players of a roster, by ESPN's id or by name."""

    @abstractmethod
    def player_ids(self, espn_ids: list[int]) -> dict[int, int]:
        """ESPN's id -> ours."""

    @abstractmethod
    def named(self, espn_ids: Sequence[int]) -> dict[int, tuple[Optional[int], str]]:
        """ESPN's id -> (ours, his name), for the players we know."""

    # ---- who a pick is of ----------------------------------------------------------------------

    @abstractmethod
    def known(self, *, player_id: Optional[int] = None, espn_id: Optional[int] = None,
              name: Optional[str] = None) -> Optional[Known]:
        """The player of one of these: our id, ESPN's, or a name that is one player's alone."""

    @abstractmethod
    def ids_of(self, espn_ids: Collection[int], names: Collection[str]) -> tuple[dict[int, int], dict[str, int]]:
        """Our ids by ESPN's, and by the normalized names that are one player's alone."""

    @abstractmethod
    def positions(self, ids: Collection[int]) -> dict[int, str]:
        """Each player's first position, by our id."""

    # ---- a draft room whose players the features service prices (`draft_seasons`) --------------

    def draft_list(self, day: date) -> DraftList:
        """Whom ESPN said to draft as of a day."""
        return DraftList()

    def draft_people(self, season: str, ids: Collection[int]) -> dict[int, Person]:
        """These players, and everybody something is expected of in a season."""
        return {}

    @abstractmethod
    def box_scores(self, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], Any]:
        """What players did on days played or on, by (our id, lineup day)."""

    def sent(self, roster: Iterable[Any]) -> dict[tuple[int, date], Any]:
        """The same, of what the provider's own read of the league said its players did (`sent_by`). It
        comes before what is stored."""
        return {(p.player_id, day): row for p in roster for day, row in (getattr(p, "_sent", None) or {}).items()}

    @abstractmethod
    def live_rows(self, roster: Iterable[Any], day: date) -> dict[int, Any]:
        """The live line of each of these players on a day, by the provider's id for him: a row with
        `game_status` (1 to come, 2 on, 3 final), `period`, `game_clock` and `last_updated`."""

    def work_left(self, roster: Iterable[Any], day: date, live: Mapping[int, Any]) -> dict[int, float]:
        """The share of a lineup day that each of these players has still to play, by the provider's id for
        him, for those whose team has started; `live` is `live_rows`' answer. Empty where his live line says it."""
        return {}

    def averages(self, ids: Sequence[int], days: Optional[int] = None) -> dict[int, Line]:
        """Each player's average line for a game of his team, this season or over its last `days` days, by
        our id: what a category league's projection adds for each game left. One who hasn't played is absent."""
        return {}

    # ---- a row of `box_scores` ------------------------------------------------

    def counted(self, row: Any, slot_id: Optional[int]) -> Any:
        """What of the row counts in a lineup slot: all of it, except in a sport where each slot is for one
        kind of player (`Sport.player_kinds`)."""
        return row

    @abstractmethod
    def line(self, row: Any) -> Line:
        """The row as category scoring adds it up."""

    @abstractmethod
    def points(self, row: Any, scoring: ResolvedScoring, position: Optional[str]) -> float:
        """What the row is worth in a league."""

    @abstractmethod
    def columns(self, row: Any) -> Mapping[str, Any]:
        """The row's stats as the fields of a player's day on the wire (schemas/matchup.py)."""

    @abstractmethod
    def live_columns(self, row: Any) -> Mapping[str, Any]:
        """The same as the fields of a player's live line (PlayerLiveStats)."""
