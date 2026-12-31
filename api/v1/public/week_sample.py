"""The sample week behind the Week desk's demo (services/desks/sample_week): a real team's desk routes, on a
made-up week, for anyone. Nothing is stored; each ask carries what was sent in the demo so far."""
from fastapi import APIRouter, Body, Path, Query, Request

from core import public_read_cache as caches
from core.http_cache import serve_cached_envelope
from core.rate_limit import limiter
from core.responses import respond
from schemas.daily_actions import DailyActionsResp
from schemas.player_lines import WINDOW_PATTERN, PlayerLinesResp
from schemas.sample_week import (
    SampleBase,
    SampleDeskReq,
    SampleDeskResp,
    SampleLaneReq,
    SampleMarketReq,
    SampleTerminalMacroReq,
    SampleTerminalPlanReq,
    SampleTerminalPlanResp,
    SampleTerminalWeekReq,
    SampleWeekResp,
)
from schemas.stream_lane import StreamLanePlanResp
from schemas.team_week import MacroName, TerminalMacroResp, TerminalWeekResp
from schemas.terminal_reads import SampleRead, SampleReadReq, SampleReadResp
from schemas.week_desk import WeekDeskMarketResp
from services.desks.sample_week import desk as sample_desk
from services.desks.sample_week import terminal as sample_terminal

router = APIRouter(prefix="/week/sample", tags=["week"])

# A press is one ask, and someone trying the desk presses often.
SAMPLE_RATE_LIMIT = "300/minute"
# A lane plan is a search, the one costly ask here, and real teams' plans run on the same server.
LANE_PLAN_RATE_LIMIT = "30/minute"


@router.get("", response_model=SampleWeekResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def get_sample_week(request: Request) -> SampleWeekResp:
    """What never changes about the sample: its breakouts, each team's games and the finished weeks."""
    return respond(sample_desk.about())


@router.post("/desk", response_model=SampleDeskResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_desk(
    request: Request, ask: SampleDeskReq = Body(default_factory=SampleDeskReq),
) -> SampleDeskResp:
    """The sample desk after a press, as `POST /teams/{id}/desk` answers a real team's. `sent` is what
    was sent in the demo so far, oldest first: the week is worked out after it, and the send that
    can't be made is refused as a real one is."""
    return respond(await sample_desk.desk(ask))


@router.post("/desk/market", response_model=WeekDeskMarketResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_market(
    request: Request, ask: SampleMarketReq = Body(default_factory=SampleMarketReq),
) -> WeekDeskMarketResp:
    """The sample's free agents weighed against the week on the desk."""
    return respond(await sample_desk.market(ask))


@router.get("/player-lines", response_model=PlayerLinesResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def get_sample_player_lines(
    request: Request,
    window: str = Query("season", pattern=WINDOW_PATTERN,
                        description="'season', or 'lN' for each player's last N games (l1 to l99)"),
) -> PlayerLinesResp:
    """The sample's players' averages over the season or their last N games, as
    `GET /teams/{id}/player-lines` gives a real team's: their own real games, on the standard scoring."""
    return await serve_cached_envelope(request, caches.SAMPLE_PLAYER_LINES, caches.key(window),
                                       lambda: sample_desk.player_lines(window))


@router.post("/actions", response_model=DailyActionsResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_actions(request: Request, ask: SampleBase = Body(default_factory=SampleBase)) -> DailyActionsResp:
    """The sample team's moves for today."""
    return respond(await sample_desk.actions(ask))


@router.post("/lane-plan", response_model=StreamLanePlanResp)
@limiter.limit(LANE_PLAN_RATE_LIMIT)
async def post_sample_lane_plan(request: Request, ask: SampleLaneReq) -> StreamLanePlanResp:
    """What a stream lane on a player's spot would do."""
    return respond(await sample_desk.lane_plan(ask))


@router.post("/terminal/week", response_model=TerminalWeekResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_terminal_week(
    request: Request, ask: SampleTerminalWeekReq = Body(default_factory=SampleTerminalWeekReq),
) -> TerminalWeekResp:
    """The terminal's layout of the sample week, as `GET /terminal/{id}/week` answers a real team's
    (team id 1, the app's demo team)."""
    return respond(await sample_terminal.week(ask))


@router.post("/terminal/macros/{name}", response_model=TerminalMacroResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_terminal_macro(
    request: Request,
    name: MacroName = Path(description="The macro: fa, worst, out, idle, bench or opp"),
    ask: SampleTerminalMacroReq = Body(default_factory=SampleTerminalMacroReq),
) -> TerminalMacroResp:
    """Who one of the terminal's macros names on the sample week, as
    `GET /terminal/{id}/macros/{name}` answers a real team's."""
    return respond(await sample_terminal.macro(name, ask))


@router.post("/terminal/plans", response_model=SampleTerminalPlanResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_terminal_plan(request: Request, ask: SampleTerminalPlanReq) -> SampleTerminalPlanResp:
    """What one of the terminal's writes would do on the sample week, as `POST /terminal/{id}/plans`
    answers a real team's, and the send that makes it (`sent`). Nothing is kept: a `y` adds `sent`
    to what the demo has sent, and the next ask refuses it if the week can't take it."""
    return respond(await sample_terminal.plan(ask))


# After the routes above: `/terminal/{what}` would otherwise take `/terminal/week` and `/terminal/plans`.
@router.post("/terminal/{what}", response_model=SampleReadResp)
@limiter.limit(SAMPLE_RATE_LIMIT)
async def post_sample_terminal_read(
    request: Request, what: SampleRead, ask: SampleReadReq = Body(default_factory=SampleReadReq),
) -> SampleReadResp:
    """What the terminal's `today`, `matchup`, `fa`, `roster`, `games` and `pickups` read of the sample
    team, as `GET /terminal/{team_id}/{what}` answers a real team's."""
    return respond(await sample_desk.terminal(what, ask))
