"""
Many players' averages over the season or their last N games, in one read: the stats the Week
desk's market shows beside each free agent, over the window the user picks.

    GET /teams/{id}/player-lines  ->  PlayerLinesService.for_team

The window counts games, not days: `l10` is a player's last ten, however long ago the first of
them was. The games and the averages are the ones `GET /players/{id}/stats` gives for the same
window (fantasy games of this season; rates from makes over attempts), so the market and a
player's own stats never disagree. Fantasy points are the league's own scoring. They are stats
shown, never prices: what a free agent is worth to the week is the pricing engine's.

Before the season's first game every line is last season's, and `season` says so. Once it is on, a
player who hasn't played yet has no line.

`averages` is the same season's games for a calculation: a category league's projected comparison
(`EspnService.get_matchup_data`), which needs whole lines, not a table's rounded ones.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Mapping, Optional, Sequence

from peewee import Case, fn

from cv_core.schedule_service import get_nba_today
from cv_core.season import previous_season, start_year
from core.settings import settings
from db.base import run_db
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from schemas.common import ApiStatus
from schemas.player_lines import PlayerLine, PlayerLinesData, PlayerLinesResp
from services.nba.player_service import _parse_window_size, _season_opening_night
from services.scoring.models import StatLine
from services.scoring.points import DEFAULT_POINTS, PointsScoring
from services.scoring.resolver import resolve_scoring_for_team

# How many players one read may name: a market lists 150 free agents
MAX_PLAYERS = 200

_SUMMED = ("fpts", *StatLine.ROW_KEYS, "oreb", "dreb", "pf")


def _season_start(season: str) -> date:
    """No game of `season` is before this day, and every game of the one before it is."""
    return date(start_year(season), 8, 1)


def _totals(nba_ids: Sequence[int], games: Optional[int], start: date, end: Optional[date]) -> list[dict[str, Any]]:
    """Each player's totals over his last `games` fantasy games from `start` (up to `end`), all of them for None."""
    g = PlayerGameStats
    where = g.player_id.in_(nba_ids) & g.for_fantasy() & (g.game_date >= start)
    if end is not None:
        where &= g.game_date < end
    tens = sum(Case(None, [(stat >= 10, 1)], 0) for stat in (g.pts, g.reb, g.ast, g.stl, g.blk))
    played = g.select(
        g.player_id.alias("nba_id"), *(getattr(g, k) for k in _SUMMED), tens.alias("tens"),
        fn.ROW_NUMBER().over(partition_by=[g.player_id], order_by=[g.game_date.desc()]).alias("back"),
    ).where(where).alias("played")
    c = played.c
    query = g.select(
        c.nba_id, fn.COUNT(c.nba_id).alias("gp"), *(fn.SUM(getattr(c, k)).alias(k) for k in _SUMMED),
        fn.SUM(Case(None, [(c.tens >= 2, 1)], 0)).alias("dd"), fn.SUM(Case(None, [(c.tens >= 3, 1)], 0)).alias("td"),
    ).from_(played).group_by(c.nba_id).order_by(c.nba_id)
    if games is not None:
        query = query.where(c.back <= games)
    return list(query.dicts())


def _rate(makes: int, attempts: int) -> Optional[float]:
    return round(makes / attempts * 100, 1) if attempts else None


def _line(row: Mapping[str, Any], scoring: Optional[PointsScoring]) -> PlayerLine:
    gp = int(row["gp"])

    def per_game(total: float) -> float:
        return round(float(total) / gp, 1)

    if scoring is None:
        fpts = None
    elif scoring.is_default:
        fpts = per_game(row["fpts"])
    else:
        fpts = per_game(scoring.score(StatLine.from_dict(row)))
    return PlayerLine(
        nba_player_id=int(row["nba_id"]), gp=gp, fpts=fpts,
        **{k: per_game(row[k]) for k in ("min", "pts", "reb", "ast", "stl", "blk", "tov", "fg3m")},
        fg_pct=_rate(row["fgm"], row["fga"]), ft_pct=_rate(row["ftm"], row["fta"]),
    )


def lines(nba_ids: Sequence[int], window: str, scoring: Optional[PointsScoring]) -> PlayerLinesData:
    """Blocking: each player's averages over `window`. `scoring` None (a category league) gives no
    fantasy points."""
    season, last = settings.nba_season, previous_season(settings.nba_season)
    ids = sorted({int(i) for i in nba_ids if int(i) > 0})
    if not ids:
        return PlayerLinesData(window=window, season=season)
    games = _parse_window_size(window)
    opening = _season_opening_night() or _season_start(season)
    rows = _totals(ids, games, opening, None)
    if not rows and not PlayerGameStats.select().where(
            (PlayerGameStats.game_date >= opening) & PlayerGameStats.for_fantasy()).exists():
        season, rows = last, _totals(ids, games, _season_start(last), opening)
    return PlayerLinesData(window=window, season=season, lines=[_line(r, scoring) for r in rows])


def averages(nba_ids: Sequence[int], days: Optional[int] = None) -> dict[int, StatLine]:
    """Blocking: each player's average line this season, or over its last `days` days, by NBA id. One who hasn't
    played in them is absent."""
    ids = sorted({int(i) for i in nba_ids if int(i) > 0})
    if not ids:
        return {}
    start = _season_opening_night() or _season_start(settings.nba_season)
    if days is not None:
        start = max(start, get_nba_today() - timedelta(days=days))
    return {int(row["nba_id"]): StatLine.from_dict({k: v for k, v in row.items() if k != "nba_id"}).scaled(1 / row["gp"])
            for row in _totals(ids, None, start, None)}


def _team_lines(team_id: int, nba_ids: Sequence[int], window: str) -> PlayerLinesData:
    scoring = resolve_scoring_for_team(team_id)
    return lines(nba_ids, window, None if scoring.is_categories else scoring.points)


def _resp(data: PlayerLinesData) -> PlayerLinesResp:
    return PlayerLinesResp(status=ApiStatus.SUCCESS, message=f"{len(data.lines)} player(s)", data=data)


class PlayerLinesService:

    @staticmethod
    async def for_team(team_id: int, nba_ids: Sequence[int], window: str) -> PlayerLinesResp:
        """These players' averages over `window`, fantasy points under the team's league."""
        return _resp(await run_db("player_lines.team", _team_lines, team_id, nba_ids, window))

    @staticmethod
    async def standard(nba_ids: Sequence[int], window: str) -> PlayerLinesResp:
        """The same under the standard scoring (the demo's league)."""
        return _resp(await run_db("player_lines.standard", lines, nba_ids, window, DEFAULT_POINTS))
