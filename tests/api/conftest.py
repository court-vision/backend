"""
API test fixtures.

Provides a test FastAPI app that:
- Skips lifespan (no init_db / close_db)
- Overrides Clerk auth with a fixed fake user payload
- Has rate limiter attached (required by @limiter.limit decorators)
- Installs the real exception handlers + CORS (`setup_middleware`) and the
  `RequestContextMiddleware`, so responses carry the envelope and headers
  production does
- Does NOT add DatabaseMiddleware — API tests monkeypatch services instead

Clients use `raise_server_exceptions=False` so an unhandled error is asserted
as the 500 envelope rather than re-raised into the test.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

from core.clerk_auth import get_current_user, verify_clerk_token
from cv_core.correlation_middleware import RequestContextMiddleware
from core.middleware import setup_middleware
from core.rate_limit import limiter, rate_limit_exceeded_handler

# Fixed fake user for all authenticated test requests
FAKE_USER = {
    "clerk_user_id": "user_test_123",
    "email": "test@courtvision.dev",
}


@pytest.fixture(autouse=True)
def execute_mocked_db_operations_without_postgres(monkeypatch):
    """API tests mock repositories/services and intentionally skip Postgres.

    Preserve the async scheduling boundary while replacing only the runtime's
    connection wrapper. Dedicated DB-runtime tests exercise the real executor
    admission/cancellation behavior.
    """
    from api import deps
    from core import health
    from services.leagues import owned_teams

    async def direct_run_db(operation_name, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(deps, "run_db", direct_run_db)
    monkeypatch.setattr(owned_teams, "run_db", direct_run_db)
    monkeypatch.setattr(health, "run_db", direct_run_db)


@pytest.fixture(autouse=True)
def empty_response_caches():
    """Rendered-response caches are module-level; a leftover entry from one test
    would serve another test's stubbed service."""
    from api.v1.internal.rankings import RESPONSE_CACHE as LEAGUE_CACHE
    from api.v1.public.rankings import RESPONSE_CACHE as PUBLIC_CACHE

    for cache in (PUBLIC_CACHE, LEAGUE_CACHE):
        cache.clear()
    yield
    for cache in (PUBLIC_CACHE, LEAGUE_CACHE):
        cache.clear()


def make_test_app() -> FastAPI:
    """
    Build a FastAPI app for API tests.

    Wires routers and middleware identically to main.py but skips the
    lifespan handler (no DB init) and the DatabaseMiddleware. Auth is
    overridden via dependency_overrides so Clerk JWT validation is bypassed.
    """
    from fastapi import APIRouter
    from api.deps import signed_in_user
    from api.v1.internal import (
        teams, yahoo,
        matchups, streamers, notifications, api_keys,
        rankings as internal_rankings, sqlmate as internal_sqlmate,
        drafts, dime_draft, lineup_editor, jobs, team_streamers, roster_transactions,
        connections, ai, scheduled_pickups, stream_lanes, lineup_snapshots,
        app_map, holds, protections, team_activity, flows, team_week,
        terminal_reads, week_desk, cv, app_sign_in, guest, move_outcomes,
    )
    from api.v1.public import (
        rankings, players, games,
        teams as public_teams,
        ownership, analytics, schedule,
        live as live_public,
        sports,
        sqlmate as public_sqlmate,
        week_sample,
        terminal_reads as public_terminal_reads,
        cv as public_cv,
        app_sign_in as public_app_sign_in,
        guest as public_guest,
    )

    app = FastAPI(title="Court Vision API (test)")

    # Rate limiter must be on app.state for @limiter.limit decorators to work
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

    # Same stack as main.py minus the DatabaseMiddleware
    app.add_middleware(RequestContextMiddleware)
    setup_middleware(app)

    # Override auth — replaces verify_clerk_token, get_current_user and what get_db_user
    # asks with a no-arg lambda so no HTTPBearer / JWKS validation runs
    app.dependency_overrides[verify_clerk_token] = lambda: FAKE_USER
    app.dependency_overrides[get_current_user] = lambda: FAKE_USER
    app.dependency_overrides[signed_in_user] = lambda: FAKE_USER

    # Public routes
    api_v1_public = APIRouter(prefix="/v1")
    api_v1_public.include_router(rankings.router)
    api_v1_public.include_router(players.router)
    api_v1_public.include_router(games.router)
    api_v1_public.include_router(sports.router)
    api_v1_public.include_router(public_teams.router)
    api_v1_public.include_router(ownership.router)
    api_v1_public.include_router(analytics.router)
    api_v1_public.include_router(schedule.router)
    api_v1_public.include_router(live_public.router)
    api_v1_public.include_router(public_sqlmate.router)
    api_v1_public.include_router(week_sample.router)
    api_v1_public.include_router(public_terminal_reads.router)
    api_v1_public.include_router(public_cv.router)
    api_v1_public.include_router(public_app_sign_in.router)
    api_v1_public.include_router(public_guest.router)
    app.include_router(api_v1_public)

    # Internal routes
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
    api_v1_internal.include_router(flows.router)
    api_v1_internal.include_router(team_week.router)
    api_v1_internal.include_router(terminal_reads.router)
    api_v1_internal.include_router(week_desk.router)
    api_v1_internal.include_router(cv.router)
    api_v1_internal.include_router(app_sign_in.router)
    api_v1_internal.include_router(guest.router)
    app.include_router(api_v1_internal)

    return app


@pytest.fixture
def app():
    """Test FastAPI app with auth overrides and no DB middleware."""
    return make_test_app()


@pytest.fixture
def client(app):
    """TestClient for public routes (no auth header needed)."""
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def authed_client(app):
    """
    TestClient for internal routes.

    The Authorization header satisfies any middleware that checks for its
    presence, though the token value is irrelevant — auth is overridden.
    """
    return TestClient(
        app,
        headers={"Authorization": "Bearer fake-jwt-token"},
        raise_server_exceptions=False,
    )


@pytest.fixture
def owned(monkeypatch):
    from api import deps
    from services.accounts import user_sync_service
    user = MagicMock(); user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(lambda c, e: user))
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: SimpleNamespace(team_id=7, user_id_id=42))


@pytest.fixture
def as_user_42(monkeypatch):
    from services.accounts import user_sync_service
    user = MagicMock()
    user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user",
                        staticmethod(lambda clerk_id, email: user))
