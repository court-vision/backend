"""Football: a lineup a week, and the facts in `nfl.*`.

A week is filed under its lineup day, the Tuesday ESPN's scoring period opens on; the tables go by the
season's year and ESPN's week, and the calendar takes one to the other. A player's id is ESPN's own.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

from cv_core.nba_calendar import EASTERN
from cv_core.sports import NFL
from services.sports.base import GameOn, Resolve, SportFacts

if TYPE_CHECKING:
    from services.scoring.resolver import ResolvedScoring

STATUS = {1: "scheduled", 2: "in_progress", 3: "final"}
QUARTER_S = 15 * 60


@dataclass(frozen=True)
class FootballGame:
    home_team_id: str
    away_team_id: str
    game_date: date                 # of the kickoff, Eastern
    start_time_et: Optional[time]
    status: str
    game_status: int                # the same by its number, as a live line has it
    period: Optional[int] = None
    clock: Optional[str] = None


@dataclass(frozen=True)
class WeekLine:
    """What a player did in a week, by our stat keys, and how his game stands."""

    player_id: int
    line: Mapping[str, float] = field(default_factory=dict)
    official: Optional[float] = None        # his points as ESPN counted them in this league
    game_status: int = 1
    period: Optional[int] = None
    game_clock: Optional[str] = None
    last_updated: Optional[datetime] = None


#: Long enough for one that went to overtime
SURELY_OVER = timedelta(hours=4)


def _status(game: Any, now: datetime) -> int:
    """How a game stands: as the table has it, and by its kickoff until the table hears of it."""
    if game.status != 1 or now < game.kickoff_at:
        return game.status
    return 3 if now - game.kickoff_at > SURELY_OVER else 2


def _share_left(game: FootballGame) -> float:
    """The share of a game that has started still to play, on its quarter and clock; overtime counts as
    none, and a half when it has no clock."""
    if game.game_status == 3:
        return 0.0
    try:
        minutes, seconds = (int(x) for x in (game.clock or "").split(":"))
    except ValueError:
        return 0.5
    if game.period is None:
        return 0.5
    left = max(0, 4 - game.period) * QUARTER_S + (minutes * 60 + seconds if game.period <= 4 else 0)
    return min(left / (4 * QUARTER_S), 1.0)


class Football(SportFacts):
    sport = NFL
    score_views = ("mMatchupScore",)
    surely_over = SURELY_OVER
    score_decimals = 2

    def day_name(self, day: date) -> str:
        week = self.period_of(day)
        return f"Wk {week}" if week is not None else super().day_name(day)

    def sent_by(self, player: Mapping[str, Any]) -> dict[date, Any]:
        """ESPN sends every rostered player's week with the league, and it moves with the games:
        `statSourceId` 0 is what happened, `statSplitTypeId` 1 a week, `appliedTotal` its points there."""
        return {
            self.day_of(int(s["scoringPeriodId"])): WeekLine(
                int(player["id"]), self.sport.espn_line(s["stats"]), s.get("appliedTotal"))
            for s in player.get("stats") or ()
            if s.get("statSourceId") == 0 and s.get("statSplitTypeId") == 1 and s.get("scoringPeriodId") and s.get("stats")
            and s.get("seasonId") in (None, int(self.calendar.season))
        }

    def settled(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        if period is None:
            return None
        by_week = side.get("pointsByScoringPeriod") or {}
        return round(sum(float(points or 0) for week, points in by_week.items() if int(week) < period), 2)

    def scored(self, side: Mapping[str, Any], period: Optional[int]) -> Optional[float]:
        by_week = side.get("pointsByScoringPeriod") or {}
        return round(float(by_week.get(str(period)) or 0), 2)

    def _weeks(self, days: Sequence[date]) -> dict[tuple[int, int], date]:
        """(season, week) -> lineup day, of the days that are in a season."""
        out: dict[tuple[int, int], date] = {}
        for day in days:
            season = self.sport.season_on(day)
            week = self.sport.calendar(season).scoring_period(day)
            if week is not None:
                out[(int(season[:4]), week)] = self.sport.lineup_day(day)
        return out

    def games(self, days: Sequence[date]) -> dict[date, list[GameOn]]:
        from cv_core.db.models.nfl import Game

        now = datetime.now(timezone.utc)
        out: dict[date, list[GameOn]] = {}
        for (season, week), day in self._weeks(days).items():
            for g in Game.select().where((Game.season == season) & (Game.week == week)).order_by(Game.kickoff_at, Game.id):
                kickoff = g.kickoff_at.astimezone(EASTERN)
                status = _status(g, now)
                out.setdefault(day, []).append(FootballGame(
                    g.home_team, g.away_team, kickoff.date(), kickoff.time().replace(tzinfo=None),
                    STATUS[status], status, g.period, g.clock))
        return out

    def shares_left(self, day: date) -> Optional[dict[str, float]]:
        return {team: _share_left(g) for g in self.games_on(day) if g.game_status > 1
                for team in (g.home_team_id, g.away_team_id)}

    def resolver(self, roster: Iterable[Any]) -> Resolve:
        return lambda player: player.player_id

    def player_ids(self, espn_ids: list[int]) -> dict[int, int]:
        return {i: i for i in espn_ids}

    def named(self, espn_ids: Sequence[int]) -> dict[int, tuple[Optional[int], str]]:
        from cv_core.db.models.nfl import Player

        if not espn_ids:
            return {}
        return {r.id: (r.id, r.name) for r in Player.select(Player.id, Player.name).where(Player.id.in_(list(espn_ids)))}

    def box_scores(self, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], Any]:
        from cv_core.db.models.nfl import PlayerWeek

        rows: dict[tuple[int, date], Any] = {}
        if not ids:
            return rows
        for (season, week), day in self._weeks(days).items():
            for p in PlayerWeek.select().where(
                (PlayerWeek.season == season) & (PlayerWeek.week == week) & PlayerWeek.player_id.in_(list(ids))
            ):
                rows[(p.player_id, day)] = WeekLine(p.player_id, p.line)
        return rows

    def live_rows(self, roster: Iterable[Any], day: date) -> dict[int, Any]:
        players = list(roster)
        lines = {**self.box_scores([p.player_id for p in players], [day]), **self.sent(players)}
        games = {team: g for g in self.games_on(day) for team in (g.home_team_id, g.away_team_id)}
        out: dict[int, Any] = {}
        for p in players:
            row, game = lines.get((p.player_id, day)), games.get(p.team)
            if game is None or game.game_status < 2 or (row is None and game.game_status == 3):
                continue
            row = row or WeekLine(p.player_id)              # he hasn't done anything yet
            out[p.player_id] = replace(row, game_status=game.game_status, period=game.period, game_clock=game.clock)
        return out

    def points(self, row: Any, scoring: ResolvedScoring, position: Optional[str]) -> float:
        """ESPN's own count where it sent one. Ours is near it: a league can pay for what a line doesn't
        hold, such as the yards of a field goal."""
        return round(row.official if row.official is not None else scoring.points.points(row.line, position), 2)

    def columns(self, row: Any) -> Mapping[str, Any]:
        return {"stats": dict(row.line)}

    def live_columns(self, row: Any) -> Mapping[str, Any]:
        return {"stats": dict(row.line)}
