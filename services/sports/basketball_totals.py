"""What basketball players did over a season or part of it, added up from their game logs: the Week desk's market
shows it (`services/nba/player_lines_service.py`), and a category league's projected comparison adds it up for
each game left (`Basketball.averages`)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Optional, Sequence

from peewee import Case, fn

from core.settings import settings
from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.schedule_service import get_nba_today, get_season_bounds
from cv_core.season import start_year
from services.scoring.models import StatLine

SUMMED = ("fpts", *StatLine.ROW_KEYS, "oreb", "dreb", "pf")


def season_opening_night() -> Optional[date]:
    """Opening night of the active season, or None if the calendar isn't available."""
    try:
        return get_season_bounds().opening_night
    except Exception:
        return None


def season_start(season: str) -> date:
    """No game of `season` is before this day, and every game of the one before it is."""
    return date(start_year(season), 8, 1)


def totals(nba_ids: Sequence[int], games: Optional[int], start: date, end: Optional[date]) -> list[dict[str, Any]]:
    """Each player's totals over his last `games` fantasy games from `start` (up to `end`), all of them for None."""
    g = PlayerGameStats
    where = g.player_id.in_(nba_ids) & g.for_fantasy() & (g.game_date >= start)
    if end is not None:
        where &= g.game_date < end
    tens = sum(Case(None, [(stat >= 10, 1)], 0) for stat in (g.pts, g.reb, g.ast, g.stl, g.blk))
    played = g.select(
        g.player_id.alias("nba_id"), *(getattr(g, k) for k in SUMMED), tens.alias("tens"),
        fn.ROW_NUMBER().over(partition_by=[g.player_id], order_by=[g.game_date.desc()]).alias("back"),
    ).where(where).alias("played")
    c = played.c
    query = g.select(
        c.nba_id, fn.COUNT(c.nba_id).alias("gp"), *(fn.SUM(getattr(c, k)).alias(k) for k in SUMMED),
        fn.SUM(Case(None, [(c.tens >= 2, 1)], 0)).alias("dd"), fn.SUM(Case(None, [(c.tens >= 3, 1)], 0)).alias("td"),
    ).from_(played).group_by(c.nba_id).order_by(c.nba_id)
    if games is not None:
        query = query.where(c.back <= games)
    return list(query.dicts())


def averages(nba_ids: Sequence[int], days: Optional[int] = None) -> dict[int, StatLine]:
    """Blocking: each player's average line this season, or over its last `days` days, by NBA id. One who hasn't
    played in them is absent."""
    ids = sorted({int(i) for i in nba_ids if int(i) > 0})
    if not ids:
        return {}
    start = season_opening_night() or season_start(settings.nba_season)
    if days is not None:
        start = max(start, get_nba_today() - timedelta(days=days))
    return {int(row["nba_id"]): StatLine.from_dict({k: v for k, v in row.items() if k != "nba_id"}).scaled(1 / row["gp"])
            for row in totals(ids, None, start, None)}
