"""
Fantasy-week calendar for the active season.

The generated calendar files and the week and season math over them live in
cv-core (`cv_core.season_calendar`, package data since v0.4.0); backend's
`scripts/build_season_calendar.py` writes them there. This module fills in the
active season (`settings.nba_season`, derived from today's date unless pinned)
and ESPN's fantasy day, and keeps the names both services import.

Mirrored byte-for-byte in backend and data-platform
(data-platform/scripts/check_backend_mirror.py).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

from cv_core import season_calendar as _cal
from cv_core.season_calendar import CALENDAR_DIR, CalendarKind, SeasonBounds, SeasonPhase  # noqa: F401 (re-exported)
from cv_core.season_calendar import espn_scoring_periods  # noqa: F401 (re-exported)
from cv_core.season_calendar import parse_date as _parse_date  # noqa: F401 (tests clear its cache)

from cv_core.logging import get_logger
from cv_core.nba_calendar import FANTASY_DAY_ROLLOVER_ET, fantasy_day, fantasy_day_start  # noqa: F401 (constant re-exported)
from core.settings import settings

log = get_logger("schedule_service")


# ---- files -----------------------------------------------------------------


def _season(season: Optional[str]) -> str:
    return season or settings.nba_season


def calendar_path(kind: CalendarKind, season: Optional[str] = None) -> Path:
    return _cal.calendar_path(kind, _season(season))


def _load_schedule(season: Optional[str] = None) -> dict:
    """The fantasy-week file (top-level {"schedule": {...}})."""
    return _cal.load_calendar("schedule", _season(season))


def _load_schedule_v2(season: Optional[str] = None) -> dict:
    """The per-day matchups file."""
    return _cal.load_calendar("matchupsPerDay", _season(season))


def reset_cache() -> None:
    """Forget loaded calendars (tests switch `settings.nba_season` between cases)."""
    _cal.reset_cache()


def assert_calendar_available(season: Optional[str] = None) -> None:
    """Fail fast at startup if the season's calendar files are missing."""
    _load_schedule(season)
    _load_schedule_v2(season)
    log.info("calendar_loaded", season=_season(season), weeks=get_max_week(season))


# ---- today -----------------------------------------------------------------


# ESPN's fantasy day turns at 3 AM ET (midnight Pacific): its
# `latestScoringPeriod` advances then, and the matchup scores pipeline's 02:00
# Central gate is the same moment. The rule is cv-core's
# (`cv_core.nba_calendar.fantasy_day`), shared by both services so they cannot
# drift apart again (data-platform's copy turned at 2 AM until cv-core v0.2.0).
# FANTASY_DAY_ROLLOVER_ET is re-exported here for existing importers.


def get_nba_today() -> date:
    """The ET fantasy day: before 3 AM ET counts as yesterday."""
    return _get_nba_today()


def _get_nba_today() -> date:
    """Return the current fantasy scheduling date in ET.

    Before 3 AM ET counts as yesterday — ESPN rolls its fantasy day at 3 AM
    ET (midnight Pacific), after which the new day is active.

    DO NOT collapse this onto cv_core.nba_calendar.nba_date_et. That is the NBA
    *game*-date rule (6 AM ET); this is the ESPN *fantasy*-day rule (3 AM ET),
    and they deliberately disagree for three hours a night. Conflating them is
    not hypothetical: it dropped a full day off live matchup scores whenever
    ESPN's batch ran late (see backend matchup_service's cutover notes).
    """
    return fantasy_day()


def seconds_left_in_fantasy_day(day: date, now: Optional[datetime] = None) -> int:
    """Seconds until fantasy day `day` ends at the next 3 AM ET rollover; at least 1.

    For a response built from `get_nba_today()` (the current week, the season
    day) that a client must not keep past that moment. Taking the day the
    response was built from, rather than reading the clock twice, means a body
    built a moment before the rollover is never handed out with a full day left.
    """
    now = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    return max(1, int((fantasy_day_start(day + timedelta(days=1)) - now).total_seconds()))


# ---- weeks -----------------------------------------------------------------


def iter_weeks(season: Optional[str] = None) -> Iterator[dict]:
    """Every fantasy week in order: {matchup_number, start_date, end_date, game_span, games}."""
    return _cal.iter_weeks(_season(season))


def get_max_week(season: Optional[str] = None) -> int:
    return _cal.max_week(_season(season))


def get_current_matchup(current_date: Optional[date] = None) -> Optional[dict]:
    """
    Get the current matchup info based on the provided date.

    Args:
        current_date: The date to check. Defaults to the ET fantasy day
                      (before 3 AM ET counts as yesterday).

    Returns:
        Dict with 'matchup_number', 'start_date', 'end_date', 'game_span',
        'games', and 'current_day_index', or None outside the calendar.
    """
    if current_date is None:
        current_date = _get_nba_today()
    return _cal.week_containing(current_date, _season(None))


def get_streaming_matchup(current_date: Optional[date] = None) -> Optional[dict]:
    """
    The week streaming picks are for: the current matchup, or — before opening
    night — week 1 as the *upcoming* one.

    `get_current_matchup` answers None outside the calendar, and the public
    schedule and team insights depend on that. Streamers want "the week you are
    (or will be) picking for" instead: pre-season resolves to week 1 at day 0
    with `upcoming=True`, so a manager can shop the free-agent pool for opening
    week before it starts. None after the last week (offseason proper).
    """
    if current_date is None:
        current_date = _get_nba_today()
    return _cal.streaming_week(current_date, _season(None))


def get_matchup_by_number(matchup_number: int) -> Optional[dict]:
    """Matchup info for a week number (1-based), or None if it isn't in the calendar."""
    return _cal.week_by_number(matchup_number, _season(None))


def get_remaining_games(team_abbrev: str, current_date: Optional[date] = None) -> int:
    """Number of games on or after `current_date` for a team in the current matchup."""
    return len(get_remaining_game_days(team_abbrev, current_date))


def get_matchup_dates(matchup_number: int) -> Optional[tuple[date, date]]:
    """(start_date, end_date) for a week number, or None."""
    matchup = get_matchup_by_number(matchup_number)
    if not matchup:
        return None
    return (matchup["start_date"], matchup["end_date"])


def get_dates_for_scoring_periods(scoring_periods: list[int]) -> Optional[tuple[date, date]]:
    """
    Combined date range covering the given ESPN *weekly* scoring-period ids.

    Playoff rounds map one matchup period to several ids (e.g. [22, 23]).
    Ids outside the calendar are ignored; None when none match.
    """
    return _cal.dates_for_scoring_periods(scoring_periods, _season(None))


# ---- season bounds ---------------------------------------------------------


def get_season_bounds(season: Optional[str] = None) -> SeasonBounds:
    return _cal.season_bounds(_season(season))


def get_season_phase(today: Optional[date] = None, season: Optional[str] = None) -> SeasonPhase:
    """preseason (from the first preseason game to opening night), regular, or offseason."""
    return _cal.season_phase(today or _get_nba_today(), _season(season))


def season_day(today: Optional[date] = None, season: Optional[str] = None) -> Optional[int]:
    """1-based day of the regular season (ESPN's scoringPeriodId), None outside it."""
    return _cal.season_day(today or _get_nba_today(), _season(season))


def date_for_espn_scoring_period(period_id: int, season: Optional[str] = None) -> date:
    """ESPN's day-granular scoringPeriodId → calendar date (1 = opening night)."""
    return _cal.date_for_espn_scoring_period(period_id, _season(season))


# ---- provider period resolution --------------------------------------------


def get_espn_matchup_dates(
    matchup_period_map: Optional[dict],
    current_matchup_period: int,
    latest_scoring_period: Optional[int] = None,
) -> Optional[tuple[date, date]]:
    """
    Date range of an ESPN matchup period.

    Primary: the league's `scheduleSettings.matchupPeriods` weekly ids indexed
    into our calendar (they match when ESPN merges the All-Star weeks the way
    the calendar does). Safety net: `status.latestScoringPeriod` is a DAY index,
    so if that day falls outside the resolved range (or nothing resolved), the
    calendar week containing that day wins and a warning is logged — the
    current week stays right even if ESPN's numbering diverges from ours.
    """
    ids = espn_scoring_periods(matchup_period_map, current_matchup_period)
    dates = get_dates_for_scoring_periods(ids)

    if latest_scoring_period:
        try:
            today = date_for_espn_scoring_period(int(latest_scoring_period))
        except (TypeError, ValueError, FileNotFoundError):
            today = None
        if today is not None and (dates is None or not (dates[0] <= today <= dates[1])):
            week = get_current_matchup(today)
            if week is not None:
                log.warning(
                    "espn_period_misaligned",
                    matchup_period=current_matchup_period, scoring_periods=ids,
                    latest_scoring_period=latest_scoring_period, day=str(today),
                    resolved=[str(d) for d in dates] if dates else None,
                    calendar_week=week["matchup_number"],
                )
                return (week["start_date"], week["end_date"])
    return dates


# ---- team schedule helpers -------------------------------------------------


def get_remaining_game_days(team_abbrev: str, current_date: Optional[date] = None) -> list[int]:
    """Remaining game day indices (0-indexed) for a team in the current matchup."""
    if current_date is None:
        current_date = _get_nba_today()
    return _cal.remaining_game_days(team_abbrev, current_date, _season(None))


def _find_b2b_pairs(game_days: list[int]) -> list[tuple[int, int]]:
    """Consecutive day pairs (back-to-backs) in a sorted list of day indices."""
    return _cal.back_to_back_pairs(game_days)


def has_remaining_b2b(team_abbrev: str, current_date: Optional[date] = None) -> bool:
    """True if the team has at least one remaining back-to-back in the current matchup."""
    return len(_find_b2b_pairs(get_remaining_game_days(team_abbrev, current_date))) > 0


def get_b2b_game_count(team_abbrev: str, current_date: Optional[date] = None) -> int:
    """Number of remaining game days that are part of a back-to-back (days 3-4 and 6-7 → 4)."""
    b2b_days: set[int] = set()
    for day1, day2 in _find_b2b_pairs(get_remaining_game_days(team_abbrev, current_date)):
        b2b_days.add(day1)
        b2b_days.add(day2)
    return len(b2b_days)


def get_teams_with_b2b(current_date: Optional[date] = None) -> list[str]:
    """Teams with at least one remaining back-to-back in the current matchup."""
    if current_date is None:
        current_date = _get_nba_today()

    matchup = get_current_matchup(current_date)
    if not matchup:
        return []
    return sorted(team for team in matchup["games"].keys() if has_remaining_b2b(team, current_date))


def get_upcoming_games_on_date(date: date) -> list[dict]:
    """Games on a date from the per-day file ([{homeTeam, awayTeam}]; [] if none)."""
    return _cal.games_on_date(date, _season(None))
