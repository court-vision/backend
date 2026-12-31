"""
Our availability verdicts as the roster tools read them (nba.player_availability,
written by data-platform's availability pipeline; the news plan's steps 3b and 6).

    GET /teams/{id}/availability  ->  AvailabilityService.for_team

One row per player per game date: out, doubtful, questionable, day_to_day, probable or
available, the source that decided it (`decided_by`), the reason and when it last changed. The
Week desk paints its cells from these, with ESPN's status string as the fallback for a
player we hold no verdict on. Auto-lineup and "Optimize today" (`steering.team_fill`), daily
actions (services/moves/daily_actions_service.py) and the late-scratch swap
(services/moves/late_scratch_service.py) put them in place of ESPN's status when planning slots
(`board_verdicts`); IR moves stay on ESPN's own injury flag, since ESPN decides who may go on IR.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from cv_core.logging import get_logger
from cv_core.schedule_service import get_nba_today
from db.base import run_db
from schemas.availability import TeamAvailabilityData, TeamAvailabilityResp, Verdict
from schemas.common import ApiStatus
from services.sports import facts_of

log = get_logger("availability")

# The verdicts that keep a player off the floor, or likely do
SITS = frozenset({"out", "doubtful"})

# How many players and days one read may name (both rosters of a matchup, a week of days)
MAX_PLAYERS = 60
MAX_DAYS = 14


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def rows(nba_ids: Sequence[int], start: date, end: date) -> list[Verdict]:
    """Blocking: every verdict for these players from `start` to `end`, by player then date."""
    from cv_core.db.models.nba.availability import PlayerAvailability
    ids = sorted({int(i) for i in nba_ids})
    if not ids:
        return []
    found = (PlayerAvailability.select()
             .where(PlayerAvailability.player.in_(ids) & (PlayerAvailability.game_date >= start)
                    & (PlayerAvailability.game_date <= end))
             .order_by(PlayerAvailability.player, PlayerAvailability.game_date))
    return [
        Verdict(
            nba_player_id=int(r.player_id), game_date=r.game_date.isoformat(), verdict=r.verdict,
            final=bool(r.final), decided_by=r.decided_by, reason=r.reason, detail=r.detail,
            expected_return=r.expected_return.isoformat() if r.expected_return else None,
            previous_verdict=r.previous_verdict, changed_at=_aware(r.changed_at),
        )
        for r in found
    ]


# How far back ESPN's injury list is looked for: it is stored again on every date
_LIST_WITHIN = timedelta(days=2)


def espn_list(nba_ids: Sequence[int], today: date) -> dict[int, tuple[Optional[str], Optional[date]]]:
    """Blocking: what ESPN's injury list last said of each of these players: the injury and the day it
    has him back. Read from the report log, since a verdict keeps only the words of the source that
    decided it, and the NBA's report, which decides most, gives no day."""
    from cv_core.db.models.nba.availability import AvailabilityReport as Report
    ids = sorted({int(i) for i in nba_ids})
    if not ids:
        return {}
    found = (Report.select(Report.player, Report.reason, Report.expected_return)
             .where(Report.player.in_(ids) & (Report.source == "espn_injuries")
                    & (Report.game_date >= today - _LIST_WITHIN) & (Report.game_date <= today + timedelta(days=1)))
             .distinct([Report.player])
             .order_by(Report.player, Report.observed_at.desc(), Report.id.desc()))
    return {int(r.player_id): (r.reason, r.expected_return) for r in found}


def returns(nba_ids: Sequence[int], start: date, end: date, today: date) -> list[Verdict]:
    """Blocking: what being out now says about each of these players on the days from `start` to `end`.
    The pipeline rules on the games at hand, so a week further ahead has no verdict of its own. From
    the day ESPN's injury list has him back he is "day_to_day", as the pipeline reads that day too;
    before it nothing is said, so he stays out. With no such day, or one that has passed, nobody
    knows: he is "questionable" all along. Either way his price carries the chance that he is back."""
    listed = espn_list(nba_ids, today)
    out: list[Verdict] = []
    for pid in sorted({int(i) for i in nba_ids}):
        injury, back = listed.get(pid, (None, None))
        if back is not None and back >= today:
            first = max(start, back)
            said = Verdict(nba_player_id=pid, game_date=first.isoformat(), verdict="day_to_day",
                           decided_by="espn_injuries", reason=injury, expected_return=back.isoformat())
        else:
            first = start
            said = Verdict(nba_player_id=pid, game_date=first.isoformat(), verdict="questionable",
                           reason=f"{injury}, no return date yet" if injury else "no return date yet")
        out.extend(said.model_copy(update={"game_date": (first + timedelta(days=i)).isoformat()})
                   for i in range((end - first).days + 1))
    return out


def planner_verdicts(found: Sequence[Verdict], game_date: date) -> dict[int, tuple[str, Optional[str]]]:
    """NBA id -> (verdict, the one before it) on that day, as `planner_players` takes them."""
    day = game_date.isoformat()
    return {v.nba_player_id: (v.verdict, v.previous_verdict) for v in found if v.game_date == day}


async def board_verdicts(state: Any, day: Optional[date], *,
                         context: Optional[Mapping[str, Any]] = None) -> Optional[dict[int, tuple[str, Optional[str]]]]:
    """Our verdicts on a lineup board's players for `day`, as the fill plans on them
    (`planner_verdicts`). None when we hold none or they can't be read (logged), and ESPN's
    statuses stand: a failed read must never stop auto-lineup. None too for a sport we give no
    verdicts on, whose players' ids are not the NBA's."""
    if not facts_of(state).verdicts:
        return None
    ids = [p.nba_player_id for p in getattr(state, "players", ()) if getattr(p, "nba_player_id", None) is not None]
    if day is None or not ids:
        return None
    try:
        found = await AvailabilityService.today(ids, day)
    except Exception as exc:
        log.warning("board_verdicts_failed", error=f"{type(exc).__name__}: {exc}", **dict(context or {}))
        return None
    return planner_verdicts(found, day) or None


class AvailabilityService:

    @staticmethod
    async def for_team(nba_ids: Sequence[int], start: date, end: date) -> TeamAvailabilityResp:
        """The verdicts on these players (the matchup's two rosters) for those days."""
        ids = sorted({int(i) for i in nba_ids if int(i) > 0})[:MAX_PLAYERS]
        found = await run_db("availability.team", rows, ids, start, end)
        return TeamAvailabilityResp(
            status=ApiStatus.SUCCESS,
            message=f"{len(found)} verdict(s)",
            data=TeamAvailabilityData(start=start.isoformat(), end=end.isoformat(), verdicts=found),
        )

    @staticmethod
    async def returns(nba_ids: Sequence[int], start: date, end: date) -> list[Verdict]:
        """These players, all out now, on the days of a later week."""
        return await run_db("availability.returns", returns, list(nba_ids), start, end, get_nba_today())

    @staticmethod
    async def today(nba_ids: Sequence[int], game_date: date) -> list[Verdict]:
        """The verdicts on these players for one day (daily actions)."""
        return await run_db("availability.today", rows, list(nba_ids), game_date, game_date)
