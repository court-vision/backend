"""Football: a lineup a week, and the facts in `nfl.*`.

A week is filed under its lineup day, the Tuesday ESPN's scoring period opens on; the tables go by the
season's year and ESPN's week, and the calendar takes one to the other. A player's id is ESPN's own.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from cv_core.nba_calendar import EASTERN
from cv_core.sports import NFL
from services.sports.base import GameOn
from services.sports.espn import STATUS, EspnSport, ProGame, StatRow

QUARTER_S = 15 * 60
#: Long enough for one that went to overtime
SURELY_OVER = timedelta(hours=4)


def _status(game: Any, now: datetime) -> int:
    """How a game stands: as the table has it, and by its kickoff until the table hears of it."""
    if game.status != 1 or now < game.kickoff_at:
        return game.status
    return 3 if now - game.kickoff_at > SURELY_OVER else 2


def _share_left(game: ProGame) -> float:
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


class Football(EspnSport):
    sport = NFL
    split = 1
    surely_over = SURELY_OVER
    score_decimals = 2

    def day_name(self, day: date) -> str:
        week = self.period_of(day)
        return f"Wk {week}" if week is not None else super().day_name(day)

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
                out.setdefault(day, []).append(ProGame(
                    g.home_team, g.away_team, kickoff.date(), kickoff.time().replace(tzinfo=None),
                    STATUS[status], status, g.period, g.clock))
        return out

    def shares_left(self, day: date) -> Optional[dict[str, float]]:
        return {team: _share_left(g) for g in self.games_on(day) if g.game_status > 1
                for team in (g.home_team_id, g.away_team_id)}

    def _names(self, ids: Sequence[int]) -> dict[int, str]:
        from cv_core.db.models.nfl import Player

        return dict(Player.select(Player.id, Player.name).where(Player.id.in_(list(ids))).tuples())

    def box_scores(self, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], Any]:
        from cv_core.db.models.nfl import PlayerWeek

        rows: dict[tuple[int, date], Any] = {}
        if not ids:
            return rows
        for (season, week), day in self._weeks(days).items():
            for p in PlayerWeek.select().where(
                (PlayerWeek.season == season) & (PlayerWeek.week == week) & PlayerWeek.player_id.in_(list(ids))
            ):
                rows[(p.player_id, day)] = StatRow(p.player_id, p.line)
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
            row = row or StatRow(p.player_id)              # he hasn't done anything yet
            out[p.player_id] = replace(row, game_status=game.game_status, period=game.period, game_clock=game.clock)
        return out
