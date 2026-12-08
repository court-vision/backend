from fastapi import APIRouter, Depends, Query
from services.matchup_service import MatchupService
from schemas.matchup import MatchupReq, MatchupResp, MatchupScoreHistoryResp, LiveMatchupResp, DailyMatchupResp, WeeklyMatchupResp, SeasonSummaryResp, PastWeeksResp
from services.past_week_service import PastWeekService
from core.clerk_auth import get_current_user
from core.responses import respond
from api.deps import OwnedTeamContext, get_owned_team


router = APIRouter(prefix="/matchups", tags=["matchups"])


@router.post('/current', response_model=MatchupResp)
async def get_current_matchup(
    matchup_req: MatchupReq,
    _: dict = Depends(get_current_user)
) -> MatchupResp:
    """
    Get current week's matchup with projections.

    Requires league_info with credentials and team name.
    Returns both teams' rosters, current scores, and projected final scores.
    No matchup (bye week / offseason) is a 200 with `data: null` and a message.
    """
    return respond(await MatchupService.get_current_matchup(
        matchup_req.league_info,
        matchup_req.avg_window
    ))


@router.get('/current/{team_id}', response_model=MatchupResp)
async def get_matchup_by_team(
    avg_window: str = Query(
        default="season",
        pattern="^(season|last_7|last_14|last_30)$",
        description="Averaging window: season, last_7, last_14, or last_30"
    ),
    team: OwnedTeamContext = Depends(get_owned_team)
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
    team: OwnedTeamContext = Depends(get_owned_team)
) -> LiveMatchupResp:
    """
    Get the current matchup with live in-game stats per player.

    Combines ESPN/Yahoo live scores (correct for custom league scoring) with
    per-player box score stats from the live pipeline (written every 15 s
    while games are on; `live_age_ms` says how old the newest is).
    Players with no game today have live=null. Includes all roster slots
    (active and bench) so the frontend can render the full matchup layout.
    """
    return respond(await MatchupService.get_live_matchup_by_team_id(team.user_id, team.team_id, reuse_from))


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
    team: OwnedTeamContext = Depends(get_owned_team)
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
    team: OwnedTeamContext = Depends(get_owned_team)
) -> PastWeeksResp:
    """
    Every finished week of the team's season (ESPN teams), oldest first: its
    dates, opponent and final, from the stored lineups. The Week desk's week
    picker. No provider read.
    """
    return respond(await PastWeekService.weeks(team))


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


@router.get('/daily/{team_id}', response_model=DailyMatchupResp)
async def get_daily_matchup(
    date: str = Query(
        ...,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Target date in YYYY-MM-DD format"
    ),
    team: OwnedTeamContext = Depends(get_owned_team)
) -> DailyMatchupResp:
    """
    Get daily drill-down for a matchup day.

    For past dates: returns player box score stats from player_game_stats.
    For future dates: returns which players have games scheduled.
    For today: returns stats so far (frontend should prefer live endpoint).
    """
    from datetime import date as date_type
    target_date = date_type.fromisoformat(date)
    return await MatchupService.get_daily_matchup(team.user_id, team.team_id, target_date)
