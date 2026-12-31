"""cv's routes (api/v1/public/cv.py, api/v1/internal/cv.py) and where its token is taken
(api.deps.signed_in_user). The flow against the real tables is in
tests/integration/test_cv_sign_in_integration.py."""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from api import deps
from core import cv_tokens
from core.rate_limit import limiter
from services.accounts import cv_sign_in
from services.accounts.cv_sign_in import CvUser, StartedLogin
from tests.api.conftest import make_test_app
from tests.api.test_auth import UNAUTHENTICATED_INTERNAL_ROUTES

pytestmark = [pytest.mark.api]

BEARER = {"Authorization": "Bearer cvt_of-a-terminal"}


@pytest.fixture(autouse=True)
def fresh_limits():
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def terminal(monkeypatch):
    """A client whose every call goes through the real sign-in check, with a good cv token."""
    asked = []

    def user_of(token):
        asked.append(token)
        return CvUser(token_id=5, user_id=11, clerk_user_id="user_11") if token == "cvt_of-a-terminal" else None

    monkeypatch.setattr(cv_sign_in, "user_of", user_of)
    app = make_test_app()
    app.dependency_overrides.clear()
    client = TestClient(app, raise_server_exceptions=False)
    client.asked = asked
    return client


def _internal_routes(app):
    from fastapi.routing import APIRoute, iter_route_contexts

    return [(method, route.path)
            for route in iter_route_contexts(app.routes)
            if isinstance(route.original_route, APIRoute) and route.path.startswith("/v1/internal")
            and route.path not in UNAUTHENTICATED_INTERNAL_ROUTES
            for method in route.methods]


# What a route may say to a cv token it has no use for: ours, where a person signs in; Clerk's or
# the service's own, where the route asks for that and never looks for a cv token.
REFUSALS = {"CV_TOKEN_NOT_ALLOWED", "INVALID_TOKEN", "HTTP_401", "APP_MAP_DISABLED", "APP_MAP_UPLOAD_DISABLED"}


def _filled(path: str) -> str:
    """A route's path with something in each of its places."""
    import re
    return re.sub(r"\{[^}]+\}", "7", path)


def test_a_cv_token_is_the_user_it_was_approved_by(terminal, monkeypatch):
    from services.leagues.team_service import TeamService
    from schemas.common import ApiStatus
    from schemas.team import TeamGetResp

    seen = []

    async def get_teams(user_id):
        seen.append(user_id)
        return TeamGetResp(status=ApiStatus.SUCCESS, message="ok", data=[])

    monkeypatch.setattr(TeamService, "get_teams", get_teams)
    assert terminal.get("/v1/internal/teams/", headers=BEARER).status_code == 200
    assert seen == [11]


def test_a_signed_out_token_is_401_wherever_it_is_sent(terminal):
    for method, path in (("GET", "/v1/internal/teams/"), ("POST", "/v1/internal/teams/add")):
        r = terminal.request(method, path, headers={"Authorization": "Bearer cvt_revoked"})
        assert r.status_code == 401
        assert r.json()["error_code"] == "CV_TOKEN_INVALID"


def test_every_other_internal_route_refuses_a_good_token(terminal):
    """The whole API, route by route: a cv token opens what CV_ROUTES names and nothing more."""
    routes = _internal_routes(terminal.app)
    assert len(routes) > 80, "the route walk is broken"
    opened = []
    for method, path in routes:
        if cv_tokens.reaches(method, _filled(path)):
            opened.append(f"{method} {path}")
            continue
        r = terminal.request(method, _filled(path), headers=BEARER)
        assert r.json()["error_code"] in REFUSALS, f"{method} {path} answered {r.status_code}"
    # The terminal's own routes are its by their address, however many there are.
    own = [route for route in opened if " /v1/internal/terminal/" in route]
    assert "GET /v1/internal/terminal/{team_id}/week" in own
    assert sorted(set(opened) - set(own)) == [
        "DELETE /v1/internal/cv/me",
        "GET /v1/internal/cv/me",
        "GET /v1/internal/teams/",
        "GET /v1/internal/teams/overview",
        "POST /v1/internal/ai/conversations",
        "POST /v1/internal/ai/conversations/{conversation_id}/turns",
    ]


def test_the_host_header_cant_dress_up_a_path(terminal):
    """`request.url` is built with the Host header, so a caller could write an open path into it."""
    r = terminal.get("/v1/internal/connections/", headers={**BEARER, "Host": "x/v1/internal/terminal/1/week?"})
    assert r.status_code in (400, 403)


def test_the_app_maps_crawl_writes_nothing_with_a_cv_token_either(terminal):
    r = terminal.delete("/v1/internal/cv/me", headers={**BEARER, "X-App-Map-Crawl": "1"})
    assert (r.status_code, r.json()["error_code"]) == (403, "APP_MAP_READ_ONLY")


def test_a_browser_session_still_goes_to_clerk(terminal):
    r = terminal.get("/v1/internal/teams/", headers={"Authorization": "Bearer not-a-real-jwt"})
    assert (r.status_code, r.json()["error_code"]) == (401, "INVALID_TOKEN")
    r = terminal.get("/v1/internal/teams/")
    assert (r.status_code, r.json()["error_code"]) == (401, "AUTH_REQUIRED")
    assert terminal.asked == []


@pytest.fixture
def no_db(monkeypatch):
    """The routes' DB operations run in place."""
    from api.v1.internal import cv as internal_cv
    from api.v1.public import cv as public_cv

    async def direct(_name, fn, *args):
        return fn(*args)

    monkeypatch.setattr(public_cv, "run_db", direct)
    monkeypatch.setattr(internal_cv, "run_db", direct)


def test_starting_a_login_points_at_the_approve_page(client, no_db, monkeypatch):
    from core.settings import settings

    monkeypatch.setattr(settings, "frontend_url", "https://www.courtvision.dev/")
    named = []

    def start(name):
        named.append(name)
        return StartedLogin(device_code="long", code="WDJB-MJHT", expires_at=datetime.now(timezone.utc))

    monkeypatch.setattr(cv_sign_in, "start", start)
    r = client.post("/v1/cv/login", json={"name": "mbp"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["data"] == {
        "device_code": "long", "code": "WDJB-MJHT", "url": "https://www.courtvision.dev/cv?code=WDJB-MJHT",
        "expires_in_seconds": 600, "poll_seconds": 2,
    }
    assert named == ["mbp"]


@pytest.mark.parametrize("answer", [("pending", None), ("approved", "cvt_x"), ("denied", None), ("expired", None)])
def test_trading_a_login_in(client, no_db, monkeypatch, answer):
    monkeypatch.setattr(cv_sign_in, "claim", lambda device_code: answer)
    r = client.post("/v1/cv/login/token", json={"device_code": "long"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["data"] == {"state": answer[0], "token": answer[1]}


def test_logins_are_rate_limited(client, no_db, monkeypatch):
    monkeypatch.setattr(cv_sign_in, "start", lambda name: StartedLogin("d", "WDJB-MJHT", datetime.now(timezone.utc)))
    codes = [client.post("/v1/cv/login", json={}).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


def test_whoami_is_for_terminals(authed_client, monkeypatch):
    """A browser session has no token of cv's to name or to end."""
    monkeypatch.setattr(deps, "_get_or_create_user_context", lambda clerk_user_id, email: deps.UserContext(user_id=11))
    for method in ("GET", "DELETE"):
        r = authed_client.request(method, "/v1/internal/cv/me")
        assert (r.status_code, r.json()["error_code"]) == (404, "NOT_A_TERMINAL")
