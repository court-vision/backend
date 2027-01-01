"""
Players a move already made drops: on today's ESPN roster, gone from tomorrow's.

After today's first tip ESPN makes an add and drop as tomorrow's business: the player it drops
plays out today on today's roster, flagged as dropped, and ESPN refuses any other move of him
("X has already been flagged as dropped", met by a Dime chip on 2026-12-23). Tomorrow's board
already leaves him out, so the players on today's board and off tomorrow's are those, and only
today's board holds any. (A move to IR counts from tomorrow too, services/moves/next_day.py, but ESPN still
moves that player among today's seats.)

The automations and Dime plan on a board with them held (`held`: locked, as a player whose game has
started is), so no fill, IR move, late-scratch swap or chip moves them, and Dime's proposals that
name one are refused in `words`. The terminal's plans and the Week desk's drop and add rules read the
same thing off the week's boards in the features service (`roster_rules::gone_after`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Mapping, Optional

from cv_core.logging import get_logger
from schemas.common import FantasyProvider
from schemas.lineup_editor import LineupState
from services.moves.next_day import next_day_period

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("flagged_drops")


def words(name: str) -> str:
    """Why he can't be moved or dropped today, as the terminal says it."""
    return f"{name} is dropped already: a move made earlier takes him off tomorrow's roster, so ESPN won't move him today."


def gone(today: LineupState, tomorrow: LineupState) -> frozenset[int]:
    """The players on today's board whom tomorrow's leaves out."""
    stays = {p.player_id for p in tomorrow.players}
    return frozenset(p.player_id for p in today.players if p.player_id not in stays)


async def read(team_id: int, league_info: Any, state: LineupState, *,
               slots: Optional[Mapping[str, int]] = None, now: Optional[datetime] = None,
               league_now: Optional[LeagueNow] = None) -> frozenset[int]:
    """The players a move made after today's first tip drops, when `state` is today's ESPN board and
    the tip has passed: tomorrow's board is read to find them. None otherwise (before the tip, a later
    day's board, the season's last day, another provider), and none when tomorrow's board can't be
    read (logged) or doesn't look whole: ESPN still refuses such a move itself, so a player held
    wrongly costs more than one left free.

    Tomorrow's board is read for today's own ESPN team (its id, never a name or SWID match), and a
    board for another team or day, or with nobody on it, names nobody."""
    from services.leagues.providers import get_provider_adapter

    if getattr(league_info, "provider", None) != FantasyProvider.ESPN or state.future:
        return frozenset()
    tomorrow = next_day_period(state, now or datetime.now(timezone.utc))
    if tomorrow is None:
        return frozenset()
    if state.espn_team_id is None or not state.players:
        return frozenset()
    bound = league_info.model_copy(update={"espn_team_id": state.espn_team_id})
    try:
        later = await get_provider_adapter(league_info.provider).read_lineup(
            team_id, bound, fallback_slot_counts=slots, scoring_period_id=tomorrow, with_values=False,
            league_now=league_now)
    except Exception as exc:
        log.warning("flagged_drops_tomorrow_read_failed", team_id=team_id, error=str(exc))
        return frozenset()
    if later.espn_team_id != state.espn_team_id or later.scoring_period_id != tomorrow or not later.players:
        log.warning("flagged_drops_tomorrow_not_whole", team_id=team_id, espn_team_id=later.espn_team_id,
                    period=later.scoring_period_id, players=len(later.players))
        return frozenset()
    return gone(state, later)


def held(state: LineupState, ids: frozenset[int]) -> LineupState:
    """The board with those players locked where ESPN has them."""
    if not ids:
        return state
    players = [p.model_copy(update={"locked": True}) if p.player_id in ids else p for p in state.players]
    return state.model_copy(update={"players": players})


async def held_board(team_id: int, league_info: Any, state: LineupState, *,
                     slots: Optional[Mapping[str, int]] = None, now: Optional[datetime] = None,
                     league_now: Optional[LeagueNow] = None) -> LineupState:
    """Today's board with the players a move already made drops held (`read`, `held`)."""
    return held(state, await read(team_id, league_info, state, slots=slots, now=now, league_now=league_now))
