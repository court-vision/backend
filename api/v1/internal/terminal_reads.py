"""What the terminal reads to manage a team day to day (services/desks/terminal_reads.py): a route for each
command, answered on the team's week as ESPN holds it. `tz` is the zone its times print in (an IANA
name, ET by default; anything else is a 400 TZ_INVALID). A team with no matchup now answers with no
data, and what a command can't be answered with is a 400 in the words the terminal prints."""
from typing import Optional

from fastapi import APIRouter, Depends, Query

from api.deps import OwnedTeamContext, get_owned_team
from core.responses import respond
from schemas.team_week import MAX_DAYS
from schemas.terminal_reads import (
    MAX_FREE_AGENTS,
    MAX_LOG,
    MAX_NEWS,
    FaStatus,
    TerminalFreeAgentsResp,
    TerminalGamesResp,
    TerminalLogResp,
    TerminalMatchupResp,
    TerminalNewsResp,
    TerminalPickupsResp,
    TerminalRosterResp,
    TerminalTodayResp,
    TerminalWhereResp,
)
from services.desks import terminal_reads

router = APIRouter(prefix="/terminal/{team_id}", tags=["terminal"])

Tz = Query(default=None, max_length=64, description="IANA time zone for times (America/Chicago); default ET")
Day = Query(default=None, ge=0, lt=MAX_DAYS, description="A day of the week, by index")


@router.get("/today", response_model=TerminalTodayResp)
async def get_terminal_today(tz: Optional[str] = Tz, team: OwnedTeamContext = Depends(get_owned_team)) -> TerminalTodayResp:
    """Today's moves, as the Week desk lists them (`GET /teams/{team_id}/actions`), each with the
    terminal command that makes it."""
    return respond(await terminal_reads.today(team, tz))


@router.get("/matchup", response_model=TerminalMatchupResp)
async def get_terminal_matchup(
    day: Optional[int] = Day, tz: Optional[str] = Tz, team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalMatchupResp:
    """The score and the projected finish, a category league's categories and record, the chance to win,
    and one day spot against spot (`day`; today without one)."""
    return respond(await terminal_reads.matchup(team, day, tz))


@router.get("/fa", response_model=TerminalFreeAgentsResp)
async def get_terminal_free_agents(
    day: Optional[int] = Day,
    pos: Optional[str] = Query(default=None, max_length=20, description="C, G, PG/SF: any of the positions named"),
    n: Optional[int] = Query(default=None, ge=1, le=MAX_FREE_AGENTS, description="How many; default 15"),
    status: Optional[FaStatus] = Query(default=None, description="Only those on waivers, or only those free to add"),
    tz: Optional[str] = Tz,
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalFreeAgentsResp:
    """The free agents by what each adds to the projected week, with the cheapest player to lose given
    up when the roster is full. With `day`, only those who play it, by what each adds to it."""
    return respond(await terminal_reads.free_agents(team, day=day, pos=pos, n=n, status=status, tz=tz))


@router.get("/roster", response_model=TerminalRosterResp)
async def get_terminal_roster(
    them: bool = Query(default=False, description="The opponent's"), tz: Optional[str] = Tz,
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalRosterResp:
    """A side's players in lineup order: each day's game, what each is worth a game, his health and
    what is up with him (protected, streamed, leaving for a scheduled pickup)."""
    return respond(await terminal_reads.roster(team, them, tz))


@router.get("/games", response_model=TerminalGamesResp)
async def get_terminal_games(
    when: Optional[str] = Query(default=None, max_length=20,
                                description="today, tomorrow, yesterday, a weekday, 12/25 or 2026-12-25"),
    tz: Optional[str] = Tz, team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalGamesResp:
    """A night's games, each with who of the team's matchup plays in it when the night is one of the
    week's. A night it can't read is a 400 NIGHT_INVALID."""
    return respond(await terminal_reads.games(team, when, tz))


@router.get("/pickups", response_model=TerminalPickupsResp)
async def get_terminal_pickups(tz: Optional[str] = Tz, team: OwnedTeamContext = Depends(get_owned_team)) -> TerminalPickupsResp:
    """The pickups scheduled for later days, what became of the last week's, and the adds left."""
    return respond(await terminal_reads.pickups(team, tz))


@router.get("/news", response_model=TerminalNewsResp)
async def get_terminal_news(
    player: Optional[int] = Query(default=None, gt=0, description="NBA player id"),
    espn_id: Optional[int] = Query(default=None, gt=0, description="ESPN player id, without an NBA one"),
    n: Optional[int] = Query(default=None, ge=1, le=MAX_NEWS, description="How many items; default 10"),
    tz: Optional[str] = Tz, team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalNewsResp:
    """One player's verdict and latest news items, or without one the latest on the roster."""
    return respond(await terminal_reads.news(team, player=player, espn_id=espn_id, n=n, tz=tz))


@router.get("/log", response_model=TerminalLogResp)
async def get_terminal_log(
    n: Optional[int] = Query(default=None, ge=1, le=MAX_LOG, description="How many changes; default 12"),
    tz: Optional[str] = Tz, team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalLogResp:
    """The changes made to the roster and the lineups in the last two weeks, newest first: by you, by an
    automation, by Dime, or on ESPN itself. `ok` is false for one ESPN refused or that never ran."""
    return respond(await terminal_reads.changes(team, n, tz))


@router.get("/whereis", response_model=TerminalWhereResp)
async def get_terminal_whereis(
    player: Optional[int] = Query(default=None, gt=0, description="NBA player id"),
    espn_id: Optional[int] = Query(default=None, gt=0, description="ESPN player id"),
    team: OwnedTeamContext = Depends(get_owned_team),
) -> TerminalWhereResp:
    """Who in the team's league has a player: the team, or nobody (free to add, or on waivers). ESPN
    leagues only."""
    return respond(await terminal_reads.whereis(team, player=player, espn_id=espn_id))
