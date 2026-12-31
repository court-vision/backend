from functools import partial

from fastapi import APIRouter, Depends, Query
from services.leagues import league_reader
from services.desks.matchup_service import MatchupService
from schemas.matchup import MatchupResp, MatchupScoreHistoryResp, LiveMatchupResp, WeeklyMatchupResp, SeasonSummaryResp, PastWeeksResp, UpcomingWeeksResp
from services.desks.past_week_service import PastWeekService
from services.desks.upcoming_week_service import UpcomingWeekService
from core.responses import respond
from api.deps import OwnedTeamContext, get_owned_team, get_team_of_any_sport


router = APIRouter(prefix="/matchups", tags=["matchups"])


@router.get('/current/{team_id}', response_model=MatchupResp)
async def get_matchup_by_team(
    avg_window: str = Query(
        default="season",
        pattern="^(season|last_7|last_14|last_30)$",
        description="Averaging window: season, last_7, last_14, or last_30"
    ),
    team: OwnedTeamContext = Depends(get_team_of_any_sport)
) -> MatchupResp:
    """
    Get matchup for a saved team using the team's stored league info.

    This endpoint is convenient when you have a saved team and don't want
    to pass all the league credentials again.
    """
    return respond(await MatchupService.get_matchup_by_team_id(
        team.user_id,
        team.team_id,
        avg_window
    ))


@router.get('/live/{team_id}', response_model=LiveMatchupResp)
async def get_live_matchup(
    reuse_from: int | None = Query(
        default=None,
        ge=0,
        description=(
            "The provider_read_ms of the answer the caller holds. Given, the ESPN/Yahoo read behind this "
            "answer may be one made in the last 25 seconds, never one older than the caller's; the box "
            "scores are read now either way. Left out, the provider is read."
        ),
    ),
    team: OwnedTeamContext = Depends(get_team_of_any_sport)
) -> LiveMatchupResp:
    """
    Get the current matchup with live in-game stats per player.

    Combines ESPN/Yahoo live scores (correct for custom league scoring) with
    per-player box score stats from the live pipeline (written every 15 s
    while games are on; `live_age_ms` says how old the newest is).
    Players with no game today have live=null. Includes all roster slots
    (active and bench) so the frontend can render the full matchup layout.
    """
    return respond(await MatchupService.get_live_matchup_by_team_id(
        team.user_id, team.team_id, reuse_from, read_league=partial(league_reader.read, team)))


@router.get('/history/{team_id}', response_model=MatchupScoreHistoryResp)
async def get_matchup_score_history(
    matchup_period: int | None = Query(
        default=None,
        description="Specific matchup period (week number). If omitted, returns the latest."
    ),
    team: OwnedTeamContext = Depends(get_owned_team)
) -> MatchupScoreHistoryResp:
    """
    Get daily score history for a team's matchup period.

    Returns historical daily snapshots of both teams' scores for charting
    the score progression over time.
    """
    return respond(await MatchupService.get_score_history(team.team_id, matchup_period))


@router.get('/week/{team_id}', response_model=WeeklyMatchupResp)
async def get_weekly_matchup(
    matchup_period: int | None = Query(
        default=None,
        ge=1,
        description="A finished matchup period (week number) to read from the stored lineups. "
                    "Omitted: the current week."
    ),
    team: OwnedTeamContext = Depends(get_team_of_any_sport)
) -> WeeklyMatchupResp:
    """
    Get all days in a matchup period in a single request.

    The current week (no `matchup_period`): one ESPN/Yahoo API call returns
    per-day player data for every day in the matchup period. Today is ESPN's
    own current day (the team's lineup board's), so the day ESPN rolled past at
    3 AM ET is past at once. Past days carry both sides' lineups as they stood
    (stored nightly; ESPN's history read live for last night when it isn't
    stored yet), and their totals count the active slots.

    A finished week (`matchup_period`, ESPN teams): built from the stored
    lineups and box scores with no provider read, every day past, plus `final`.
    404 WEEK_NOT_STORED when none of its lineups are stored, 400
    WEEK_NOT_FINISHED for a week not over yet.
    """
    if matchup_period is not None:
        return respond(await PastWeekService.week(team, matchup_period))
    return await MatchupService.get_weekly_matchup(team.user_id, team.team_id)


@router.get('/past-weeks/{team_id}', response_model=PastWeeksResp)
async def get_past_weeks(
    team: OwnedTeamContext = Depends(get_team_of_any_sport)
) -> PastWeeksResp:
    """
    Every finished week of the team's season (ESPN teams), oldest first: its
    dates, opponent and final, from the stored lineups. The Week desk's week
    picker. No provider read.
    """
    return respond(await PastWeekService.weeks(team))


@router.get('/upcoming-weeks/{team_id}', response_model=UpcomingWeeksResp)
async def get_upcoming_weeks(
    team: OwnedTeamContext = Depends(get_team_of_any_sport)
) -> UpcomingWeeksResp:
    """
    Every week of the team's season after the one under way (ESPN teams), soonest
    first: its dates and opponent, from the league's schedule. The Week desk's week
    picker. A playoff round has no opponent until ESPN seeds it.
    """
    return respond(await UpcomingWeekService.weeks(team))


@router.get('/season-summary/{team_id}', response_model=SeasonSummaryResp)
async def get_season_summary(
    team: OwnedTeamContext = Depends(get_owned_team)
) -> SeasonSummaryResp:
    """
    Get the full-season W/L record, total points, and per-week results for a team.

    Aggregates DailyMatchupScore snapshots across all matchup periods.
    The last snapshot per period is used as the final score for that week.
    """
    return await MatchupService.get_season_summary(team.team_id)
