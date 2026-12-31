"""The iPhone app's routes (api/v1/public/app_sign_in.py, api/v1/internal/app_sign_in.py) and where its key is
taken (api.deps.signed_in_user). The flow against the real tables is in
tests/integration/test_app_sign_in_integration.py."""

import pytest
from fastapi.testclient import TestClient

from api import deps
from core import app_keys
from core.rate_limit import limiter
from services.accounts import app_sign_in, cv_sign_in
from services.accounts.cv_sign_in import CvUser
from tests.api.conftest import make_test_app
from tests.api.test_cv_sign_in import _filled, _internal_routes

pytestmark = [pytest.mark.api]

BEARER = {"Authorization": "Bearer cva_of-a-phone"}
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
SECRET = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"

# What a route may say to an app's key it has no use for: ours, where a person signs in; Clerk's or the
# service's own, where the route asks for that and never looks for the key.
REFUSALS = {"APP_KEY_NOT_ALLOWED", "INVALID_TOKEN", "HTTP_401", "APP_MAP_DISABLED", "APP_MAP_UPLOAD_DISABLED"}


@pytest.fixture(autouse=True)
def fresh_limits():
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def phone(monkeypatch):
    """A client whose every call goes through the real sign-in check, with a good key."""
    monkeypatch.setattr(cv_sign_in, "user_of", lambda key: CvUser(token_id=5, user_id=11, clerk_user_id="user_11")
                        if key == "cva_of-a-phone" else None)
    app = make_test_app()
    app.dependency_overrides.clear()
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def no_db(monkeypatch):
    """The routes' DB operations run in place."""
    from api.v1.internal import app_sign_in as internal
    from api.v1.public import app_sign_in as public

    async def direct(_name, fn, *args):
        return fn(*args)

    monkeypatch.setattr(public, "run_db", direct)
    monkeypatch.setattr(internal, "run_db", direct)


@pytest.fixture
def signed_in(authed_client, monkeypatch):
    """A client signed in on the website, whose user is known without a table to look in."""
    monkeypatch.setattr(deps, "_get_or_create_user_context", lambda clerk_user_id, email: deps.UserContext(user_id=11))
    return authed_client


def test_the_key_is_the_user_who_said_yes(phone, monkeypatch):
    from schemas.common import ApiStatus
    from schemas.team import TeamGetResp
    from services.leagues.team_service import TeamService

    seen = []

    async def get_teams(user_id):
        seen.append(user_id)
        return TeamGetResp(status=ApiStatus.SUCCESS, message="ok", data=[])

    monkeypatch.setattr(TeamService, "get_teams", get_teams)
    assert phone.get("/v1/internal/teams/", headers=BEARER).status_code == 200
    assert seen == [11]


def test_a_signed_out_phone_is_401_wherever_it_calls(phone):
    for method, path in (("GET", "/v1/internal/teams/"), ("POST", "/v1/internal/teams/add")):
        r = phone.request(method, path, headers={"Authorization": "Bearer cva_ended"})
        assert (r.status_code, r.json()["error_code"]) == (401, "APP_KEY_INVALID")


def test_every_other_internal_route_refuses_a_good_key(phone):
    """The whole API, route by route: the key opens what APP_ROUTES names and nothing more."""
    routes = _internal_routes(phone.app)
    assert len(routes) > 80, "the route walk is broken"
    opened = []
    for method, path in routes:
        if app_keys.reaches(method, _filled(path)):
            opened.append(f"{method} {path}")
            continue
        r = phone.request(method, _filled(path), headers=BEARER)
        assert r.json()["error_code"] in REFUSALS, f"{method} {path} answered {r.status_code}"
    assert sorted(opened) == [
        "DELETE /v1/internal/app/me",
        "GET /v1/internal/ai/checkins",
        "GET /v1/internal/ai/usage",
        "GET /v1/internal/app/me",
        "GET /v1/internal/matchups/live/{team_id}",
        "GET /v1/internal/matchups/past-weeks/{team_id}",
        "GET /v1/internal/matchups/upcoming-weeks/{team_id}",
        "GET /v1/internal/streamers/breakout",
        "GET /v1/internal/teams/",
        "GET /v1/internal/teams/overview",
        "GET /v1/internal/teams/{team_id}/activity",
        "GET /v1/internal/teams/{team_id}/holds",
        "GET /v1/internal/teams/{team_id}/pickups",
        "GET /v1/internal/teams/{team_id}/player-lines",
        "GET /v1/internal/teams/{team_id}/protections",
        "GET /v1/internal/teams/{team_id}/stream-lanes",
        "POST /v1/internal/teams/{team_id}/desk",
        "POST /v1/internal/teams/{team_id}/desk/market",
    ]


def test_the_app_maps_crawl_writes_nothing_with_the_key_either(phone):
    r = phone.delete("/v1/internal/app/me", headers={**BEARER, "X-App-Map-Crawl": "1"})
    assert (r.status_code, r.json()["error_code"]) == (403, "APP_MAP_READ_ONLY")


def test_saying_yes_sends_the_page_to_the_app(signed_in, no_db, monkeypatch):
    allowed = []

    def allow(user_id, challenge, name):
        allowed.append((user_id, challenge, name))
        return "cvc_one+time"

    monkeypatch.setattr(app_sign_in, "allow", allow)
    r = signed_in.post("/v1/internal/app/sign-ins", json={"challenge": CHALLENGE, "name": "iPhone"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["data"] == {"return_to": "visionapp://signed-in?code=cvc_one%2Btime"}
    assert allowed == [(11, CHALLENGE, "iPhone")]


@pytest.mark.parametrize("challenge", ["", CHALLENGE[:-1], CHALLENGE + "A", CHALLENGE[:-1] + "=", CHALLENGE + "\n"])
def test_a_challenge_is_a_hash_and_nothing_else(signed_in, no_db, challenge):
    r = signed_in.post("/v1/internal/app/sign-ins", json={"challenge": challenge})
    assert r.status_code == 422


@pytest.mark.parametrize("key,status", [("cva_x", 200), (None, 401)])
def test_trading_the_code_in(client, no_db, monkeypatch, key, status):
    tried = []
    monkeypatch.setattr(app_sign_in, "trade", lambda code, secret: tried.append((code, secret)) or key)
    r = client.post("/v1/app/key", json={"code": "cvc_x", "secret": SECRET})
    assert r.status_code == status
    assert tried == [("cvc_x", SECRET)]
    if key:
        assert r.json()["data"] == {"key": key}
        assert r.headers["cache-control"] == "no-store"
    else:
        assert r.json()["error_code"] == "APP_SIGN_IN_EXPIRED"


def test_trades_are_rate_limited(client, no_db, monkeypatch):
    monkeypatch.setattr(app_sign_in, "trade", lambda code, secret: None)
    codes = [client.post("/v1/app/key", json={"code": "x", "secret": SECRET}).status_code for _ in range(21)]
    assert codes == [401] * 20 + [429]


def test_whose_phone_it_is_is_for_the_app(authed_client, monkeypatch):
    """A browser session has no key of the app's to name or to end, and neither does a terminal."""
    monkeypatch.setattr(deps, "_get_or_create_user_context", lambda clerk_user_id, email: deps.UserContext(user_id=11))
    for method in ("GET", "DELETE"):
        r = authed_client.request(method, "/v1/internal/app/me")
        assert (r.status_code, r.json()["error_code"]) == (404, "NOT_THE_APP")
