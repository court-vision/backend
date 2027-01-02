"""Baseball: a lineup a day, two games of a team on some of them, and the facts in `mlb.*`.

A game that isn't played on its day has no part in it: the one played in its place is another game, on its
own day. What a player did is kept by game, and a lineup day adds up his team's games on it.

Nothing here reads an inning, so how much of a game is left goes by the time since its first pitch.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from peewee import fn

from cv_core.nba_calendar import EASTERN
from cv_core.sports import MLB
from services.scoring.models import Counts, Line
from services.sports.base import DraftList, GameOn, Person
from services.sports.espn import FINAL, ON, STATUS, TO_COME, EspnSport, ProGame, StatRow

GAME = timedelta(hours=2, minutes=45)
#: Long enough for one that waited for rain to pass
SURELY_OVER = timedelta(hours=5)
WELL = frozenset({"ACTIVE", "NORMAL"})
#: The part of a game that a starter pitches, and the part at its end that the others are used in
STARTERS_PART, RELIEF_PART = 0.6, 0.45

_SUMS = """
    select pg.player_id, stat.key, sum(stat.value::float)
    from mlb.player_games pg join mlb.games g on g.id = pg.game_id, jsonb_each_text(pg.line) stat
    where pg.player_id = any(%s) and pg.day >= %s and g.status = %s
    group by pg.player_id, stat.key
"""
# From his first game in that time on: one called up in June didn't sit out April. One who was traded has the
# games of his old team until his first with the new one
_TEAM_GAMES = """
    with teams as (
        select player_id, team, min(day) as since
        from mlb.player_games where player_id = any(%s) and day >= %s
        group by player_id, team
    ), his as (
        select *, lead(since) over (partition by player_id order by since) as until from teams
    )
    select his.player_id, count(*)
    from his join mlb.games g on his.team in (g.home_team, g.away_team) and g.status = %s
        and g.day >= his.since and (his.until is null or g.day < his.until)
    group by his.player_id
"""


def _status(game: Any, now: datetime) -> int:
    """How a game stands: as the table has it, and by its first pitch until the table hears of it."""
    if game.status == FINAL or game.starts_at is None or now < game.starts_at:
        return game.status
    return FINAL if now - game.starts_at > SURELY_OVER else ON


def _share_left(game: ProGame, now: datetime) -> float:
    if game.game_status != ON or game.starts_at is None:
        return {TO_COME: 1.0, ON: 0.5}.get(game.game_status, 0.0)
    return min(max(1.0 - (now - game.starts_at) / GAME, 0.0), 1.0)


def _his_share(position: Optional[str], row: Optional[StatRow], game_left: float) -> float:
    """What a player has left of a day, from what his team has: a hitter's is the same, a starter is done
    after the first innings, and a reliever comes in at the end, once."""
    if position == "SP":
        return max(0.0, 1.0 - (1.0 - game_left) / STARTERS_PART)
    if position == "RP":
        return 0.0 if row is not None and row.line.get("p_g") else min(1.0, game_left / RELIEF_PART)
    return game_left


class Baseball(EspnSport):
    sport = MLB
    split = 5
    lineup_views = ("mMatchupScore",)
    surely_over = SURELY_OVER
    draft_seasons = "priced"

    def games_left(self, team: str, span: Optional[tuple[date, date]], *, under_way: bool) -> int:
        """Every game, so a day with two counts twice."""
        if span is None:
            return 0
        first = max(span[0], self.today()) if under_way else span[0]
        return sum(team in (g["homeTeam"], g["awayTeam"])
                   for day in self.days(first, span[1]) for g in self.calendar.games_on_date(day))

    def games(self, days: Sequence[date]) -> dict[date, list[GameOn]]:
        from cv_core.db.models.mlb import Game
        from cv_core.db.models.mlb.games import OFF

        now = datetime.now(timezone.utc)
        rows = list(Game.select().where(Game.day.in_(list(days)) & (Game.status != OFF))
                    .order_by(Game.day, Game.starts_at.asc(nulls="last"), Game.id))
        meetings = Counter((g.day, frozenset((g.home_team, g.away_team))) for g in rows)
        out: dict[date, list[GameOn]] = {}
        for g in rows:
            start = g.starts_at.astimezone(EASTERN) if g.starts_at is not None else None
            status = _status(g, now)
            out.setdefault(g.day, []).append(ProGame(
                g.home_team, g.away_team, start.date() if start else g.day,
                start.time().replace(tzinfo=None) if start else None, STATUS[status], status,
                starts_at=g.starts_at, meetings=meetings[g.day, frozenset((g.home_team, g.away_team))], id=g.id))
        return out

    def _by_team(self, day: date) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for g in self.games_on(day):
            for team in (g.home_team_id, g.away_team_id):
                out.setdefault(team, []).append(g)
        return out

    def shares_left(self, day: date) -> Optional[dict[str, float]]:
        now = datetime.now(timezone.utc)
        return {team: sum(_share_left(g, now) for g in games) / len(games)
                for team, games in self._by_team(day).items() if any(g.game_status != TO_COME for g in games)}

    def work_left(self, roster: Iterable[Any], day: date, live: Mapping[int, Any]) -> dict[int, float]:
        shares = self.shares_left(day) or {}
        if not shares:
            return {}
        # who starts one of a day's two games has nothing to do in the other
        now, games = datetime.now(timezone.utc), {g.id: g for g in self.games_on(day)}
        own = {player: _share_left(games[game], now) for _, game, player in self._named_to_start([day]) if game in games}
        return {p.player_id: _his_share(p.position, live.get(p.player_id), own.get(p.player_id, shares[p.team]))
                for p in roster if p.team in shares}

    def _named_to_start(self, days: Sequence[date]) -> list[tuple[date, int, int]]:
        """The day, the game and the player. ESPN names them some days ahead, and changes its mind."""
        from cv_core.db.models.mlb import Game, Starter
        from cv_core.db.models.mlb.games import OFF
        from cv_core.db.models.mlb.starters import PROBABLE

        on = dict(Game.select(Game.id, Game.day).where(Game.day.in_(list(days)) & (Game.status != OFF)).tuples())
        said = Starter.latest().where(Starter.game_id.in_(list(on))) if on else ()
        return [(on[s.game_id], s.game_id, s.player_id) for s in said if s.status == PROBABLE]

    def starters(self, days: Sequence[date]) -> dict[date, set[int]]:
        out: dict[date, set[int]] = {}
        for day, _, player in self._named_to_start(days):
            out.setdefault(day, set()).add(player)
        return out

    def _players(self) -> Any:
        from cv_core.db.models.mlb import Player

        return Player

    def draft_list(self, day: date) -> DraftList:
        from cv_core.db.models.mlb import DraftMarket

        said = [row for row in DraftMarket.on(day) if row.overall_rank or row.roto_rank or row.adp]
        return DraftList(max((row.day for row in said), default=None), {row.player_id: {
            "overall_rank": row.overall_rank, "auction_value": row.auction_value,
            "roto_rank": row.roto_rank, "roto_auction_value": row.roto_auction_value, "adp": row.adp,
        } for row in said})

    def draft_people(self, season: str, ids: Collection[int]) -> dict[int, Person]:
        from cv_core.db.models.mlb import Player, Projection

        year = int(season)
        expected = Projection.select(Projection.player_id).where(
            (Projection.player_id == Player.id) & Projection.day.between(date(year, 1, 1), date(year, 12, 31)))
        return {p.id: Person(
            p.id, p.id, p.name, p.position, tuple(self.seats([self.sport.slot_names.get(s, "") for s in p.eligible_slots])),
            p.team, None if p.injury_status in WELL else p.injury_status,
        ) for p in Player.select().where(Player.id.in_(list(ids)) | fn.EXISTS(expected))}

    def box_scores(self, ids: Sequence[int], days: Sequence[date]) -> dict[tuple[int, date], Any]:
        from cv_core.db.models.mlb import PlayerGame

        rows: dict[tuple[int, date], Any] = {}
        if not ids or not days:
            return rows
        for p in PlayerGame.select().where(PlayerGame.player_id.in_(list(ids)) & PlayerGame.day.in_(list(days))):
            row, key = StatRow(p.player_id, p.line), (p.player_id, p.day)
            rows[key] = rows[key] + row if key in rows else row
        return rows

    def averages(self, ids: Sequence[int], days: Optional[int] = None) -> dict[int, Line]:
        from db.base import db

        start = self.calendar.bounds().opening_night
        if days is not None:
            start = max(start, self.today() - timedelta(days=days))
        wanted = [list(ids), start, FINAL]
        played = dict(db.execute_sql(_TEAM_GAMES, wanted).fetchall()) if ids else {}
        lines: dict[int, dict[str, float]] = {}
        for player_id, stat, total in db.execute_sql(_SUMS, wanted).fetchall() if played else ():
            if player_id in played:
                lines.setdefault(player_id, {})[stat] = total / played[player_id]
        return {player_id: Counts(line) for player_id, line in lines.items()}

    def live_rows(self, roster: Iterable[Any], day: date) -> dict[int, Any]:
        """A day with two games is final when both are, and on from the first one's start. Who sat them out
        has a row with nothing on it."""
        players = list(roster)
        lines = {**self.box_scores([p.player_id for p in players], [day]), **self.sent(players)}
        by_team = self._by_team(day)
        out: dict[int, Any] = {}
        for p in players:
            row, stands = lines.get((p.player_id, day)), {g.game_status for g in by_team.get(p.team, ())}
            if not stands - {TO_COME}:
                continue
            out[p.player_id] = replace(row or StatRow(p.player_id), game_status=FINAL if stands == {FINAL} else ON)
        return out
