"""The home side's chance to win an NBA game at each of its score snapshots.

The Scout game sheet shows it with the margin chart: the chance now, and the chance at any
point the chart is dragged to. The model is the features service's (`engine::game_chance`): the
margin still to come is a random walk that drifts by what the sides were expected to do before
the tip, its spread growing with the square root of the time left. The backend only reads the
facts it needs, both teams' records before the game (this season's games and summed margin, and
last season's), and sends them with the snapshots.

A game the service can't answer for keeps its snapshots with no chance (`home_win_chance` null)
and the sheet shows none: the backend never works one out itself.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any, Mapping, Optional

import httpx

from core.logging import get_logger
from core.season import previous_season
from db.base import DB_RUNTIME_ERRORS, db, run_db
from db.models.nba.games import season_for
from schemas.teams import GameScoreSnapshot
from services import optimizer_client

PATH = "/v1/games/chance"
# a formula per snapshot: an answer that takes longer than this is a service in trouble
TIMEOUT = httpx.Timeout(3.0, connect=0.5)
# Asks in flight at once in a process. Each holds a thread of the default pool, which the stream
# planner and the league's other features calls share, for up to TIMEOUT; a read past this shows
# no chance rather than queue there behind them.
AT_ONCE = 4
_in_flight = 0

# Both teams' finished games this season before the game's date, and all of last season's
# (preseason and All-Star games left out), as (season, team, games, summed margin).
RECORDS_SQL = """
    SELECT season, team, count(*) AS games, coalesce(sum(margin), 0) AS margin
    FROM (
        SELECT season, game_date, home_team_id AS team, home_score - away_score AS margin, season_type
        FROM nba.games
        WHERE season IN (%(season)s, %(last)s) AND status = 'final'
          AND home_score IS NOT NULL AND away_score IS NOT NULL
          AND home_team_id IN (%(home)s, %(away)s)
        UNION ALL
        SELECT season, game_date, away_team_id AS team, away_score - home_score AS margin, season_type
        FROM nba.games
        WHERE season IN (%(season)s, %(last)s) AND status = 'final'
          AND home_score IS NOT NULL AND away_score IS NOT NULL
          AND away_team_id IN (%(home)s, %(away)s)
    ) g
    WHERE coalesce(season_type, 'regular') NOT IN ('preseason', 'all_star')
      AND (season = %(last)s OR game_date < %(before)s)
    GROUP BY season, team
"""


def records(season: str, before: date, home: str, away: str) -> dict[str, dict[str, Any]]:
    """Each side's request part: `season` (games and summed margin before `before`) and
    `last_season` (null without a game)."""
    last = previous_season(season)
    rows = db.execute_sql(RECORDS_SQL, {"season": season, "last": last, "before": before,
                                        "home": home, "away": away}).fetchall()
    found = {(s, team): {"games": int(games), "margin": float(margin)} for s, team, games, margin in rows}
    return {
        team: {"season": found.get((season, team), {"games": 0, "margin": 0.0}),
               "last_season": found.get((last, team))}
        for team in (home, away)
    }


def moments(history: list[GameScoreSnapshot]) -> list[dict[str, Any]]:
    return [{"period": s.period, "clock": s.game_clock, "home_score": s.home_score,
             "away_score": s.away_score, "status": s.game_status} for s in history]


def _chances(answer: Any, count: int) -> list[Optional[float]]:
    """The answer's chances, one per snapshot; ValueError on an answer that isn't that."""
    chances = answer.get("chances") if isinstance(answer, Mapping) else None
    if not isinstance(chances, list) or len(chances) != count:
        raise ValueError("an answer without a chance for every snapshot")
    out: list[Optional[float]] = []
    for c in chances:
        if c is None:
            out.append(None)
        elif isinstance(c, (int, float)) and not isinstance(c, bool) and 0.0 <= c <= 1.0:
            out.append(float(c))
        else:
            raise ValueError("a chance that isn't one")
    return out


async def with_chances(history: list[GameScoreSnapshot], *, game_id: str, game_date: date,
                       home: str, away: str) -> list[GameScoreSnapshot]:
    """`history` with the home side's chance on every snapshot the service could read; as it
    came when there is nothing to send, the service isn't set up, is already asked `AT_ONCE`
    times, or can't answer."""
    global _in_flight
    season = season_for(game_id)
    if not history or season is None or not optimizer_client.enabled():
        return history
    log = get_logger()
    if _in_flight >= AT_ONCE:
        log.warning("game_chance_busy", in_flight=_in_flight, game_id=game_id)
        return history
    _in_flight += 1
    try:
        sides = await run_db("games.chance_records", records, season, game_date, home, away)
        body = {"home": sides[home], "away": sides[away], "moments": moments(history)}
        answer = await asyncio.to_thread(optimizer_client.post, PATH, body, TIMEOUT)
        chances = _chances(answer, len(history))
    except DB_RUNTIME_ERRORS:
        raise
    except Exception as exc:
        log.warning("game_chance_failed", error=type(exc).__name__, detail=str(exc)[:200], game_id=game_id)
        return history
    finally:
        _in_flight -= 1
    return [s.model_copy(update={"home_win_chance": c}) for s, c in zip(history, chances)]


def missing(history: list[GameScoreSnapshot], game_id: str) -> bool:
    """Whether the service is set up for this game but no snapshot of `history` carries a chance:
    the ask failed or was turned away, so a cache should ask again rather than keep the sheet
    without one. (An answer always has one: a final's last snapshot, or the tip's.)"""
    return (bool(history) and season_for(game_id) is not None and optimizer_client.enabled()
            and all(s.home_win_chance is None for s in history))
