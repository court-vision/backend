"""What the terminal reads outside a team (services/desks/terminal_reads.py): a night's games and the news."""
from typing import Optional

from fastapi import APIRouter, Query, Request

from core.rate_limit import PUBLIC_RATE_LIMIT, limiter
from core.responses import respond
from schemas.terminal_reads import MAX_NEWS, TerminalGamesResp, TerminalNewsResp
from services.desks import terminal_reads

router = APIRouter(prefix="/terminal", tags=["terminal"])

Tz = Query(default=None, max_length=64, description="IANA time zone for times (America/Chicago); default ET")


@router.get("/games", response_model=TerminalGamesResp)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_terminal_public_games(
    request: Request,
    when: Optional[str] = Query(default=None, max_length=20,
                                description="today, tomorrow, yesterday, a weekday, 12/25 or 2026-12-25"),
    tz: Optional[str] = Tz,
) -> TerminalGamesResp:
    """A night's games, tips in the reader's zone. A night it can't read is a 400 NIGHT_INVALID."""
    return respond(await terminal_reads.games(None, when, tz))


@router.get("/news", response_model=TerminalNewsResp)
@limiter.limit(PUBLIC_RATE_LIMIT)
async def get_terminal_public_news(
    request: Request,
    player: Optional[int] = Query(default=None, gt=0, description="NBA player id"),
    espn_id: Optional[int] = Query(default=None, gt=0, description="ESPN player id, without an NBA one"),
    n: Optional[int] = Query(default=None, ge=1, le=MAX_NEWS, description="How many items; default 10"),
    tz: Optional[str] = Tz,
) -> TerminalNewsResp:
    """One player's verdict and latest news items, or without one the league's latest."""
    return respond(await terminal_reads.news(None, player=player, espn_id=espn_id, n=n, tz=tz))
