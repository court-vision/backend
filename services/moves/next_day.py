"""
What counts from tomorrow. Once the day's first game has started, ESPN takes a change of the roster as the next day's: an add,
a drop, and a move to or from IR (seen on 2026-12-31: today's board stayed as it was, tomorrow's had it). A move among the
other slots still counts tonight, for whoever hasn't played.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Optional, Union

from cv_core.nba_calendar import EASTERN
from schemas.lineup_editor import LineupState


def tipped(state: LineupState, now: datetime) -> bool:
    """The board's day has passed its first tip-off (no tip known: not tipped)."""
    if not state.nba_date or not state.first_game_time_et:
        return False
    tip = EASTERN.localize(datetime.combine(date.fromisoformat(state.nba_date),
                                            time.fromisoformat(state.first_game_time_et)))
    return now >= tip


def next_day_period(state: LineupState, now: datetime) -> Optional[int]:
    """Tomorrow's ESPN day when a change of the roster sent at `now` may count from it, else None (today).
    Right at the tip ESPN may still take it for today, so the day it counts from is read off ESPN's boards
    after the write. None too on a day without games, before the tip, on the season's last day, which has no
    tomorrow, and when ESPN reports no last day: tomorrow's board can't then be read to check the move."""
    if state.scoring_period_id is None or not tipped(state, now):
        return None
    final = state.final_scoring_period_id
    if final is None or state.scoring_period_id >= final:
        return None
    return state.scoring_period_id + 1


def day_label(d: Union[date, str]) -> str:
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d:%a %b} {d.day}"
