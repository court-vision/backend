"""
What Dime's roster reads borrow from the rest of the app (the "Dime's new tools and data"
audit, 2026-12-07), so its own roster is priced the way the Week desk and the lanes price it:

- `roster_prices`: each player's prices off the pricing engine on the features service
  (`services.numbers.stream_rank.player_prices`, its season route): the rest-of-season price a drop is
  weighed at (expected points a game on his team's schedule, missed games counted against him)
  and, on the days asked for, his expected points (the line that night times his chance to play).
  Free agents already reached Dime priced this way (`get_free_agents`). Since step 7d of "Facts
  in Python, processing in Rust" the backend's own Python price reader is gone. Points leagues
  only, as the tools describe them (a league that scores double-doubles too, since the engine
  prices them); none in a categories league.
- `projection_note`: what the morning's live projection read about a player (an absence and
  its return date, a note in force, written by hand or by the analyst), as the one line the
  draft board shows beside his rank (`services.drafts.draft_live.reason_of`), off the stored snapshot
  (`services.numbers.live_projection.kept`). The analyst's reads reached Dime only through that board
  before.

Both are soft: a read that fails or has nothing to say leaves the fields out (logged), and the
tool answers as it did before.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Mapping, Optional, Sequence

from cv_core.logging import get_logger
from db.base import run_db

log = get_logger("ai.prices")


class RosterPrices:
    """The players' prices off the engine, by NBA id, with the days they were asked on."""

    def __init__(self, found: Mapping[int, Any], days: Sequence[date] = ()):
        self._found = found
        self._days = {d: i for i, d in enumerate(days)}

    def season(self, nba_id: Optional[int]) -> Optional[float]:
        found = self._found.get(nba_id) if nba_id is not None else None
        return found.per_game if found is not None else None

    def on(self, nba_id: Optional[int], day: date) -> Optional[float]:
        found = self._found.get(nba_id) if nba_id is not None else None
        i = self._days.get(day)
        return found.on(i) if found is not None and i is not None else None


async def read_roster_prices(league_info: Any, team_id: int, nba_ids: Iterable[Optional[int]],
                             days: Sequence[date] = ()) -> Optional[RosterPrices]:
    """The players' prices from the NBA's day on, and on each of `days`; None with nobody to price.
    A category league's hold no price. Raises when the features service couldn't answer."""
    from services.numbers import stream_rank

    ids = sorted({i for i in nba_ids if i is not None})
    if not ids:
        return None
    found = await stream_rank.player_prices(league_info, ids, team_id=team_id, days=list(days), points_only=True,
                                            context={"team_id": team_id, "caller": "dime_roster"})
    return RosterPrices(found, days)


async def roster_prices(league_info: Any, team_id: int, nba_ids: Iterable[Optional[int]],
                        days: Sequence[date] = ()) -> Optional[RosterPrices]:
    """`read_roster_prices`, soft: None too when the features service couldn't answer."""
    try:
        return await read_roster_prices(league_info, team_id, nba_ids, days)
    except Exception as exc:  # the prices sharpen a read, never a reason to fail it
        log.warning("ai_roster_prices_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return None


def ros_per_game(prices: Optional[RosterPrices], nba_id: Optional[int]) -> Optional[float]:
    """A player's rest-of-season price: expected points a game on his team's schedule."""
    return prices.season(nba_id) if prices is not None else None


def on_day(prices: Optional[RosterPrices], nba_id: Optional[int], day: date) -> Optional[float]:
    """A player's expected points on `day` (one of the days asked for); None when his team doesn't
    play or he isn't priced."""
    return prices.on(nba_id, day) if prices is not None else None


def priced(row: dict[str, Any], **fields: Optional[float]) -> dict[str, Any]:
    """`row` with the price fields that have a value."""
    return {**row, **{k: v for k, v in fields.items() if v is not None}}


class _Names:
    """A snapshot's player names by NBA id, looked up only for the teammate a note names."""

    def __init__(self, players: Any):
        self._players = players

    def get(self, player_id: Any, default: Optional[str] = None) -> Optional[str]:
        found = self._players.get(player_id)
        return found.name if found is not None else default


def _note(player_id: int, today: date) -> Optional[dict[str, Any]]:
    from cv_core.db.models.nba.player_injuries import PlayerInjury
    from cv_core.schedule_service import get_season_bounds

    from core.settings import settings
    from services.numbers import live_projection
    from services.drafts.draft_live import reason_of

    snap = live_projection.kept(settings.nba_season, today)
    player = snap.players.get(player_id) if snap is not None else None
    if player is None:
        return None
    hurt = PlayerInjury.get_current_status(player_id, today)
    reason = reason_of(player.parts, today, names=_Names(snap.players),  # type: ignore[arg-type]
                       espn_back=hurt.expected_return if hurt is not None else None,
                       season_end=get_season_bounds(settings.nba_season).regular_season_end)
    return {"as_of": snap.as_of.isoformat(), "reason": reason} if reason else None


async def projection_note(player_id: int, today: Optional[date] = None) -> Optional[dict[str, Any]]:
    """The projection's one line on the player this morning (`as_of`, `reason`), or None when it
    has nothing to say, carries no row for him, or can't be read."""
    from cv_core.schedule_service import get_nba_today

    try:
        return await run_db("ai.projection_note", _note, player_id, today or get_nba_today())
    except Exception as exc:
        log.warning("ai_projection_note_failed", player_id=player_id, error=f"{type(exc).__name__}: {exc}")
        return None
