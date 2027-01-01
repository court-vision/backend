"""
The day a hurt player is expected back, as the screens show it beside his status.

ESPN's injury list gives a day for most of them. For some there is a note as well, which the
analyst (or a person) wrote after reading the news, and then his price goes by the note's day. So
the note's is the one shown, and ESPN's for everybody else: a screen never says "back about Mar 2"
of a player who is priced as out until April.

The notes are read from the morning's stored projection, which says what it knew about each
player: the ones his price went by, and no note that was replaced or has run out.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Collection, Iterable, Mapping, Optional

from core.settings import settings
from cv_core.db.models.nba.player_injuries import PlayerInjury
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.nba_calendar import nba_date_et
from cv_core.schedule_service import get_season_bounds
from services.nba import live_rows


def _noted(player_ids: Collection[int], today: date) -> dict[int, Mapping[str, Any]]:
    """What this morning's projection knew of the absence of each of these players who has a note."""
    of_season, latest = live_rows.newest(settings.nba_season, today)
    if latest is None or not player_ids:
        return {}
    known = PlayerProjection.raw["parts"]["known"].as_json()
    rows = PlayerProjection.select(PlayerProjection.player, known).where(
        of_season & (PlayerProjection.as_of_date == latest) & PlayerProjection.player.in_(list(player_ids))).tuples()
    return {pid: said for pid, said in rows if isinstance(said, Mapping) and said.get("note") is not None}


def _of_note(known: Mapping[str, Any], today: date, espn: Optional[date]) -> Optional[date]:
    """The day a note gives, or None when it gives none that is still ahead."""
    if known.get("out_for_season"):
        # ESPN writes the same thing as a day next fall; the screens read any day after the season's last so
        last = get_season_bounds(settings.nba_season).regular_season_end
        return espn if espn is not None and espn > last else last + timedelta(days=1)
    back = known.get("return_date")
    day = date.fromisoformat(back) if back else None
    return day if day is not None and day > today else None


def expected_back(reports: Iterable[PlayerInjury], today: Optional[date] = None) -> dict[int, date]:
    """NBA id -> the day he is expected back, for each player these reports have hurt and somebody
    gives a day for. A day past the regular season means he is not back in it. Blocking: it reads
    the database."""
    today = today or nba_date_et()
    # a player cleared since this morning still has his note in the morning's projection
    espn = {report.player_id: report.expected_return for report in reports if report.status != "Available"}
    noted = _noted(espn, today) if espn else {}
    days = {pid: (_of_note(noted[pid], today, day) if pid in noted else None) or day for pid, day in espn.items()}
    return {pid: day for pid, day in days.items() if day is not None}
