import asyncio
import os
from contextlib import asynccontextmanager

import metrics_client
from fastapi import FastAPI, APIRouter
from metrics_client import hardware
from metrics_client.asgi import when_asked
from slowapi.errors import RateLimitExceeded

# Apply NBA API patch early, before any nba_api imports elsewhere
import utils.patches  # noqa: F401 - imported for side effect (patches nba_api)

from core.compute import start_cpu_runtime, stop_cpu_runtime
from core.event_stream import App
from core.middleware import setup_middleware
from cv_core.correlation_middleware import RequestContextMiddleware
from core.health import health_response
from core.inflight import WriteFenceMiddleware
from cv_core.logging import setup_logging, get_logger
from core.settings import settings
from core.shared_state import start_shared_state, stop_shared_state
from core.telemetry import init_sentry
from core.tracing import RequestSpanMiddleware, init_tracing
from core.watchdog import start_loop_watchdog
from core.warmup import warm_request_path
from core.rate_limit import limiter, rate_limit_exceeded_handler
from db.base import db, init_db, close_db, start_db_runtime, stop_db_runtime
from services import optimizer_shadows, request_metrics, request_timings, round_trips
from services.sqlmate_client import start_sqlmate_runtime, stop_sqlmate_runtime
from services.fantasy_writer_client import start_fantasy_writer_runtime, stop_fantasy_writer_runtime
from services.providers.http import start_provider_runtime, stop_provider_runtime
from services.providers.blocking import start_blocking_provider_runtime, stop_blocking_provider_runtime
from cv_core.schedule_service import assert_calendar_available
from api.v1.internal import (teams, yahoo, matchups, streamers, notifications,
                             api_keys, rankings as internal_rankings, sqlmate as internal_sqlmate,
                             drafts, dime_draft, lineup_editor, jobs, team_streamers, roster_transactions,
                             scheduled_pickups, stream_lanes, holds, protections,
                             connections, ai, lineup_snapshots, app_map, move_outcomes, team_activity,
                             flows, team_week, terminal_reads, week_desk, cv, guest)
from api.v1.public import (rankings, players, games, teams as public_teams, ownership, analytics,
                           schedule, live as live_public, sqlmate as public_sqlmate, timings as public_timings,
                           pages as public_pages, week_sample, terminal_reads as public_terminal_reads, cv as public_cv,
                           guest as public_guest)

# Sentry must be initialised before the app exists so its ASGI integration wraps it.
# No SENTRY_DSN (dev, tests) -> nothing happens.
init_sentry(settings, ignore_errors=[RateLimitExceeded])

def _request_finished(server, spans) -> None:
    request_metrics.finished(server, spans)
    request_timings.queue(server, spans)    # the table from before our own metrics, until they agree for a day


# Every request's time, split into where it went, for the data-platform
# dashboard's Latency page (and Railway's Traces page when tracing is on there).
if settings.request_timings_enabled:
    init_tracing(_request_finished, service_name=settings.service_name,
                 version=settings.version, database=db)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Setup structured logging first
    setup_logging(
        log_level=settings.log_level,
        json_format=settings.log_format == "json",
        service_name=settings.service_name,
        version=settings.version,
    )
    log = get_logger()
    # Once per worker process: with API_WORKERS > 1 each one logs its own pid here.
    log.info("application_starting", service=settings.service_name, version=settings.version,
             environment=settings.environment, api_workers=settings.api_workers, pid=os.getpid())

    watchdog = None
    timings = None
    trips = None
    shadows = None
    try:
        # Startup migrations are deliberately synchronous before the server
        # accepts traffic; init_db closes their connection when complete.
        init_db()
        start_db_runtime()
        start_cpu_runtime()
        start_provider_runtime()
        start_blocking_provider_runtime()
        start_sqlmate_runtime()
        start_fantasy_writer_runtime()
        log.info("database_initialized")

        # What the worker processes share (core/shared_state.py). Never fails startup.
        await start_shared_state()

        # The season's fantasy calendar must ship in the pinned cv-core (cv_core/calendars/)
        assert_calendar_available()

        # The first requests after a deploy no longer pay for the JWKS, an empty
        # DB pool and the OpenAPI schema between them (core/warmup.py). The
        # routers are all included by now, at import. Never fails startup.
        await warm_request_path(app)

        # A blocked event loop hangs every request with nothing logged; exit so Railway restarts us.
        watchdog = start_loop_watchdog(asyncio.get_running_loop(), settings.loop_watchdog_stall_s)

        if settings.request_timings_enabled:
            timings = asyncio.create_task(request_timings.keep_writing())  # noqa: TID251 goes with the old timing tables
            # Each worker's round trip to Postgres and Redis, for the timings' wire estimate.
            trips = asyncio.create_task(round_trips.keep_measuring())  # noqa: TID251 a loop that nothing ends yet (services/round_trips.py)
        # Failed calls to the features service, for the same page (services/optimizer_shadows.py).
        shadows = asyncio.create_task(optimizer_shadows.keep_writing())  # noqa: TID251 goes with the old timing tables
        # Each worker process sends its own points to the metrics proxy.
        request_metrics.start()
        metrics_client.start("backend", url=settings.metrics_url,
                             token=settings.metrics_token.get_secret_value() if settings.metrics_token else None)
        yield
    finally:
        if trips is not None:
            trips.cancel()
        if timings is not None:
            timings.cancel()
            try:  # the last few seconds of requests, while the DB runtime is still up
                await asyncio.wait_for(request_timings.flush(), 5)
            except Exception as exc:
                log.warning("request_timings_final_flush_failed", error=type(exc).__name__)
        if shadows is not None:
            shadows.cancel()
            try:
                await asyncio.wait_for(optimizer_shadows.flush(), 5)
            except Exception as exc:
                log.warning("optimizer_shadows_final_flush_failed", error=type(exc).__name__)
        await asyncio.to_thread(request_metrics.stop)
        await asyncio.to_thread(metrics_client.stop, 5)  # what is still queued goes out now
        if watchdog is not None:
            watchdog.stop()
        # All lifecycle functions are idempotent, including partial-startup cleanup.
        await stop_sqlmate_runtime()
        await stop_fantasy_writer_runtime()
        await stop_provider_runtime()
        await stop_blocking_provider_runtime()
        await stop_cpu_runtime()
        await stop_db_runtime()
        await stop_shared_state()
        close_db()
        log.info("application_stopped")


app = App(
    title="Court Vision API",
    description="Fantasy basketball analytics and insights",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    # An operation is named after its function, and so is the website's call to it (list_holds, listHolds), so no two
    # functions here share a name.
    generate_unique_id_function=lambda route: route.name,
    openapi_tags=[
        {"name": "Players", "description": "Player data and statistics"},
        {"name": "Games", "description": "Game schedule and results"},
        {"name": "Teams", "description": "Team information and schedules"},
        {"name": "Rankings", "description": "Fantasy player rankings"},
        {"name": "Ownership", "description": "ESPN roster ownership trends"},
        {"name": "Analytics", "description": "Advanced analytics and streaming recommendations (API key required)"},
    ],
)

# Add rate limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

# Add middlewares (order matters - the last added is outermost)
app.add_middleware(WriteFenceMiddleware)      # Innermost: other processes' writes, seen before the route runs
app.add_middleware(RequestContextMiddleware)  # Correlation id + one http_request log line
setup_middleware(app)                         # Exception handlers + CORS
if settings.request_timings_enabled:
    app.add_middleware(RequestSpanMiddleware)  # Outermost: each request's server span

# API v1 Public routes
api_v1_public = APIRouter(prefix="/v1")
api_v1_public.include_router(rankings.router)
api_v1_public.include_router(players.router)
api_v1_public.include_router(games.router)
api_v1_public.include_router(public_teams.router)
api_v1_public.include_router(ownership.router)
api_v1_public.include_router(analytics.router)
api_v1_public.include_router(schedule.router)
api_v1_public.include_router(live_public.router)
api_v1_public.include_router(public_sqlmate.router)
api_v1_public.include_router(public_timings.router)
api_v1_public.include_router(public_pages.router)
api_v1_public.include_router(week_sample.router)
api_v1_public.include_router(public_terminal_reads.router)
api_v1_public.include_router(public_cv.router)
api_v1_public.include_router(public_guest.router)

app.include_router(api_v1_public)

# API v1 Internal routes
api_v1_internal = APIRouter(prefix="/v1/internal")
api_v1_internal.include_router(teams.router)
api_v1_internal.include_router(yahoo.router)
api_v1_internal.include_router(matchups.router)
api_v1_internal.include_router(streamers.router)
api_v1_internal.include_router(notifications.router)
api_v1_internal.include_router(api_keys.router)
api_v1_internal.include_router(internal_rankings.router)
api_v1_internal.include_router(internal_sqlmate.router)
api_v1_internal.include_router(drafts.router)
api_v1_internal.include_router(dime_draft.router)
api_v1_internal.include_router(lineup_editor.router)
api_v1_internal.include_router(lineup_snapshots.router)
api_v1_internal.include_router(move_outcomes.router)
api_v1_internal.include_router(team_activity.router)
api_v1_internal.include_router(jobs.router)
api_v1_internal.include_router(team_streamers.router)
api_v1_internal.include_router(roster_transactions.router)
api_v1_internal.include_router(scheduled_pickups.router)
api_v1_internal.include_router(stream_lanes.router)
api_v1_internal.include_router(holds.router)
api_v1_internal.include_router(protections.router)
api_v1_internal.include_router(connections.router)
api_v1_internal.include_router(ai.router)
api_v1_internal.include_router(app_map.router)
api_v1_internal.include_router(flows.router, include_in_schema=False)   # in the contract instead (api/contract.py)
api_v1_internal.include_router(team_week.router)
api_v1_internal.include_router(terminal_reads.router)
api_v1_internal.include_router(week_desk.router)
api_v1_internal.include_router(cv.router)
api_v1_internal.include_router(guest.router)

app.include_router(api_v1_internal)

@app.get("/")
async def root():
    return {"message": "Hello, Court Visionary!"}


# Wake up server (liveness only; never touches the database)
@app.get("/ping")
async def ping():
    return {"message": "Pong!"}


# Readiness: database + calendar. 503 "degraded" when the database is unreachable.
@app.get("/health")
async def health():
    return await health_response()


# How much memory and processor this container takes, all of its workers together: gofer's clock says when to look
app.add_route("/hardware", when_asked(hardware.look), methods=["POST"], include_in_schema=False)
