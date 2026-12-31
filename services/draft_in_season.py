"""
The draft board in season: a draft held after opening night.

The board was built for draft prep. Its values come from a preseason projection
(or last season's line), its games from a full season's schedule, and its
injury flags from ESPN's draft-market snapshot, all of which stop updating on
Oct 31 (data-platform's `preseason_market_window`). A league that drafts in
November would draft on October's opinion of every player and price a full
season of games, weeks already played included.

Once a draft starts after opening night the board is valued on what the season
has shown since. The features service does that ("Facts in Python, processing
in Rust", steps 5a and 5d: `fantasy::draft`): it prices the board from the
pricing engine's own state, each player's line and a chance for each game left,
and when that state is too old to price the day it blends each player's line
with this season's games by games played. This module holds the backend's part:

- **Which rooms** (`games_from`, `drafted_on`): a live, mock or hand-entered
  room that started on or after opening night, and the stateless board in
  season. An imported room, and a room that started before opening night, keeps
  the preseason valuation, so the recap of a preseason draft still grades it on
  what was known when it was drafted.
- **This season's games** (`load_season_rows`): each player's per-game line so
  far, sent with the request.
- **Today's injuries** (`load_live_injuries`): the injury flag is today's
  report (nba.player_injuries, from ESPN, refreshed before every slate), not
  the Oct 31 snapshot.
- **The dated calendar** (`DatedWeek`): each fantasy week with the date of its
  first day, so the service keeps only today and later.

What it can't fix: ESPN's ADP is October's crowd. Availability (whether a player
lasts to the next pick) still reads it, and the board's meta says how old it is.

Pure, apart from `load_season_rows` and `load_live_injuries`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import NamedTuple, Optional

from cv_core.espn_vocab import report_status

from cv_core import nba_calendar
from services.fantasy_weeks import SampleWeek
from services.scoring.category_rank import PoolRow

# Rooms that keep the preseason valuation whenever they were made: an import
# records a draft that already happened, on the day it was imported
PRESEASON_ONLY_KINDS = frozenset({"import"})


@dataclass(frozen=True)
class DatedWeek:
    """One fantasy week with the date of its first day."""

    start: date
    week: SampleWeek


def games_from(
    today: date,
    opening_night: Optional[date],
    regular_season_end: Optional[date],
    *,
    kind: Optional[str] = None,
    started: Optional[date] = None,
) -> Optional[date]:
    """The day an in-season board counts from, or None for the preseason valuation.

    `started` is when the room started (its first pick, else when it was made);
    None for the stateless board, which goes by today alone.
    """
    if opening_night is None or regular_season_end is None:
        return None
    if not (opening_night <= today <= regular_season_end):
        return None
    if kind in PRESEASON_ONLY_KINDS:
        return None
    if started is not None and started < opening_night:
        return None
    return today


# ---- the two reads ----------------------------------------------------------


def load_season_rows(season: str) -> tuple[Optional[date], list[PoolRow]]:
    """This season's per-game rows (each player's latest season row)."""
    from services.scoring.pool import load_pool
    return load_pool(None, season=season)


class LiveInjury(NamedTuple):
    status: str                 # the board's vocabulary
    injury: Optional[str]       # "Ankle"
    back: Optional[date] = None  # the day ESPN's list has him back


def load_live_injuries(as_of: date) -> dict[int, LiveInjury]:
    """Today's injury per player: the newest current report of every player who
    isn't cleared to play."""
    from cv_core.db.models.nba.player_injuries import PlayerInjury
    out: dict[int, LiveInjury] = {}
    for report in PlayerInjury.get_injured_players(as_of):
        status = report_status(report.status)
        if status is not None:
            out[int(report.player_id)] = LiveInjury(status, report.injury_type, report.expected_return)
    return out


def fantasy_day(stamp: datetime) -> date:
    """The fantasy day a stored timestamp falls on. Rooms store naive UTC
    (datetime.utcnow()), and the fantasy day turns at 3 AM ET, so a first pick
    at 9 PM ET on Oct 19 is Oct 19, not the Oct 20 its UTC date says."""
    aware = stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)
    return nba_calendar.fantasy_day(aware)


def drafted_on(
    started_at: Optional[datetime], created_at: Optional[datetime], status: Optional[str], today: date
) -> Optional[date]:
    """The fantasy day a room's draft happens: its first pick; for a room still
    waiting for one, today (a room made in October for a November draft drafts
    in season); for a finished room that never recorded one, the day it was made."""
    if started_at is not None:
        return fantasy_day(started_at)
    if status == "active":
        return today
    return fantasy_day(created_at) if created_at is not None else None
