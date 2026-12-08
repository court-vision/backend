"""
What Dime's roster reads borrow from the rest of the app (the "Dime's new tools and data"
audit, 2026-12-07), so its own roster is priced the way the Week desk and the lanes price it:

- `roster_prices`: each player's live price (`services.live_price_service`, Live rankings
  step 8): expected points on a day (the line that night times his chance to play, a verdict
  standing on the game capping it) and the rest-of-season price a drop is weighed at
  (expected points a game on his team's schedule, missed games counted against him). Free
  agents already reached Dime priced this way (`get_free_agents`); its own roster did not.
- `projection_note`: what the morning's live projection read about a player (an absence and
  its return date, a note in force, written by hand or by the analyst), as the one line the
  draft board shows beside his rank (`services.draft_live.reason_of`). The analyst's reads
  reached Dime only through that board before.
- `win_chance`: the matchup's chance of being won from its own score and projection, the
  guess the Home desk colours a team by when the league projection has none
  (`services.matchup_odds` through `team_overview_service.guessed_chance`).

Both are soft: a read that fails or has nothing to say leaves the fields out, and the tool
answers as it did before. Points leagues only for the prices, as the Week desk (none in a
categories league or one that scores double-doubles, no snapshot fresh enough).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Optional

from core.logging import get_logger
from db.base import run_db

log = get_logger("ai.prices")


def _read(league_info: Any, team_id: int, nba_ids: list[int], today: date):
    from services import live_price_service
    from services.player_value_service import PlayerValueService

    if not live_price_service.available(today):
        return None
    scoring = PlayerValueService.scoring_for(league_info, team_id)
    return live_price_service.prices_soft(scoring, nba_ids, today=today)


async def roster_prices(league_info: Any, team_id: int, nba_ids: Iterable[Optional[int]],
                        today: Optional[date] = None):
    """The players' `LivePrices` from `today` (the NBA's day) on, or None: nothing to price,
    no prices for this league, or the read failed."""
    from services.schedule_service import get_nba_today

    ids = sorted({i for i in nba_ids if i is not None})
    if not ids:
        return None
    try:
        return await run_db("ai.roster_prices", _read, league_info, team_id, ids, today or get_nba_today())
    except Exception as exc:  # the prices sharpen a read, never a reason to fail it
        log.warning("ai_roster_prices_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return None


def ros_per_game(prices: Any, nba_id: Optional[int]) -> Optional[float]:
    """A player's rest-of-season price: expected points a game on his team's schedule."""
    found = prices.get(nba_id) if prices is not None else None
    return found.season.per_game if found is not None else None


def on_day(prices: Any, nba_id: Optional[int], day: date) -> Optional[float]:
    """A player's expected points on `day`; None when his team doesn't play or he isn't priced."""
    found = prices.get(nba_id) if prices is not None else None
    return found.on(day) if found is not None else None


def priced(row: dict[str, Any], **fields: Optional[float]) -> dict[str, Any]:
    """`row` with the price fields that have a value."""
    return {**row, **{k: v for k, v in fields.items() if v is not None}}


def win_chance(md: Any) -> Optional[float]:
    """The matchup's win chance from its own numbers (`team_overview_service.guessed_chance`),
    or None when there is nothing to guess from or the guess fails."""
    from services.team_overview_service import guessed_chance

    try:
        return guessed_chance(md, getattr(md, "projected_category_comparison", None))
    except Exception as exc:
        log.warning("ai_win_chance_failed", error=f"{type(exc).__name__}: {exc}")
        return None


class _Names:
    """A snapshot's player names by NBA id, looked up only for the teammate a note names."""

    def __init__(self, players: Any):
        self._players = players

    def get(self, player_id: Any, default: Optional[str] = None) -> Optional[str]:
        found = self._players.get(player_id)
        return found.name if found is not None else default


def _note(player_id: int, today: date) -> Optional[dict[str, Any]]:
    from services import live_price_service
    from services.draft_live import reason_of

    snap = live_price_service.snapshot(today)
    player = snap.players.get(player_id) if snap is not None else None
    if player is None:
        return None
    reason = reason_of(player.parts, today, names=_Names(snap.players))  # type: ignore[arg-type]
    return {"as_of": snap.as_of.isoformat(), "reason": reason} if reason else None


async def projection_note(player_id: int, today: Optional[date] = None) -> Optional[dict[str, Any]]:
    """The projection's one line on the player this morning (`as_of`, `reason`), or None when it
    has nothing to say, carries no row for him, or can't be read."""
    from services.schedule_service import get_nba_today

    try:
        return await run_db("ai.projection_note", _note, player_id, today or get_nba_today())
    except Exception as exc:
        log.warning("ai_projection_note_failed", player_id=player_id, error=f"{type(exc).__name__}: {exc}")
        return None
