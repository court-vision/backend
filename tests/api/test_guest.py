"""Looking at a league without an account: the public routes (api/v1/public/guest.py) and where a guest's
key is taken (api.deps.signed_in_user). Against the real tables: tests/integration/test_guests_integration.py."""

import pytest
from fastapi.testclient import TestClient

from core import guests as guest_key, rate_limit
from core.rate_limit import limiter
from cv_core.errors import BadRequestError, ProviderAuthError, ProviderTimeout
from schemas.common import ApiStatus
from schemas.guest import GuestStarted
from schemas.team import TeamGetResp
from services.accounts import guests
from services.leagues.espn_service import EspnService
from services.accounts.guests import GuestUser
from tests.api.conftest import make_test_app
from tests.api.test_cv_sign_in import _filled, _internal_routes

pytestmark = [pytest.mark.api]

BEARER = {"Authorization": "Bearer cvg_of-a-guest"}
LEAGUE = {"settings": {"name": " Corner Office "},
          "teams": [{"id": 4, "name": "Splash Dept."}, {"id": 2, "name": "Paint Beasts "}, {"id": 9, "name": None}]}


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch):
    monkeypatch.setattr(rate_limit, "guest_counts", rate_limit.GuestCounts("memory://"))
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def guest(monkeypatch):
    """A client whose every call goes through the real sign-in check, with a good guest's key."""
    monkeypatch.setattr(guests, "user_of", lambda token: GuestUser(user_id=77) if token == "cvg_of-a-guest" else None)
    app = make_test_app()
    app.dependency_overrides.clear()
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def espn(monkeypatch):
    """ESPN's answer to a read of the league, or what it fails with. Each read says whether it was a guest's."""
    answer = {"is": LEAGUE, "reads": []}

    async def fetch_league(info, views, **_):
        answer["reads"].append((info.league_id, info.espn_s2, guest_key.asking()))
        if isinstance(answer["is"], Exception):
            raise answer["is"]
        return answer["is"]

    monkeypatch.setattr(EspnService, "fetch_league", fetch_league)
    return answer


# ---- The key ----

def _teams(monkeypatch, seen):
    from services.leagues.team_service import TeamService

    async def get_teams(user_id):
        seen.append((user_id, guest_key.asking()))
        return TeamGetResp(status=ApiStatus.SUCCESS, message="ok", data=[])

    monkeypatch.setattr(TeamService, "get_teams", get_teams)


def test_a_guests_key_reads_as_the_guest_and_the_call_carries_the_mark(guest, monkeypatch):
    seen: list = []
    _teams(monkeypatch, seen)
    assert guest.get("/v1/internal/teams/", headers=BEARER).status_code == 200
    assert seen == [(77, True)]


def test_a_forgotten_key_is_401_wherever_it_is_sent(guest):
    for method, path in (("GET", "/v1/internal/teams/"), ("POST", "/v1/internal/teams/add")):
        r = guest.request(method, path, headers={"Authorization": "Bearer cvg_forgotten"})
        assert (r.status_code, r.json()["error_code"]) == (401, "GUEST_EXPIRED")


def test_the_whole_api_route_by_route(guest):
    """A guest's key opens what GUEST_ROUTES names and nothing more, and all it names is there."""
    # Clerk's or the service's own refusal, where a route asks for that and never looks for a guest's key
    refusals = {"GUEST_NEEDS_ACCOUNT", "INVALID_TOKEN", "HTTP_401", "APP_MAP_DISABLED", "APP_MAP_UPLOAD_DISABLED"}
    opened = []
    for method, path in _internal_routes(guest.app):
        if guest_key.reaches(method, _filled(path)):
            opened.append(f"{method} {path}")
            continue
        r = guest.request(method, _filled(path), headers=BEARER)
        assert r.json()["error_code"] in refusals, f"{method} {path} answered {r.status_code}"
    assert sorted(opened) == [
        "DELETE /v1/internal/guest",
        "GET /v1/internal/matchups/live/{team_id}",
        "GET /v1/internal/matchups/past-weeks/{team_id}",
        "GET /v1/internal/matchups/upcoming-weeks/{team_id}",
        "GET /v1/internal/streamers/breakout",
        "GET /v1/internal/teams/",
        "GET /v1/internal/teams/overview",
        "GET /v1/internal/teams/{team_id}/actions",
        "GET /v1/internal/teams/{team_id}/activity",
        "GET /v1/internal/teams/{team_id}/availability",
        "GET /v1/internal/teams/{team_id}/holds",
        "GET /v1/internal/teams/{team_id}/league",
        "GET /v1/internal/teams/{team_id}/league/projections",
        "GET /v1/internal/teams/{team_id}/league/streaming-line",
        "GET /v1/internal/teams/{team_id}/league/trades",
        "GET /v1/internal/teams/{team_id}/league/values",
        "GET /v1/internal/teams/{team_id}/lineup",
        "GET /v1/internal/teams/{team_id}/pickups",
        "GET /v1/internal/teams/{team_id}/player-lines",
        "GET /v1/internal/teams/{team_id}/protections",
        "GET /v1/internal/teams/{team_id}/stream-lanes",
        "POST /v1/internal/teams/{team_id}/desk",
        "POST /v1/internal/teams/{team_id}/desk/market",
        "POST /v1/internal/teams/{team_id}/stream-lanes/plan",
    ]


def test_the_breakouts_take_a_guests_key(guest, monkeypatch):
    from schemas.breakout import BreakoutResp
    from services.numbers.breakout_service import BreakoutService

    async def candidates(**_):
        return BreakoutResp(status=ApiStatus.SUCCESS, message="none", data=None)

    monkeypatch.setattr(BreakoutService, "get_breakout_candidates", candidates)
    assert guest.get("/v1/internal/streamers/breakout", headers=BEARER).status_code == 200


def test_the_host_header_cant_dress_up_a_path(guest):
    r = guest.get("/v1/internal/connections/", headers={**BEARER, "Host": "x/v1/internal/teams/1/league?"})
    assert r.status_code in (400, 403)


def test_a_visitor_has_so_many_calls_a_minute_whatever_key_they_show(guest, monkeypatch):
    _teams(monkeypatch, [])
    monkeypatch.setattr(guests, "user_of", lambda token: GuestUser(user_id=1))
    codes = [guest.get("/v1/internal/teams/", headers={"Authorization": f"Bearer cvg_{n}"}).status_code
             for n in range(301)]
    assert codes[:300] == [200] * 300
    r = guest.get("/v1/internal/teams/", headers=BEARER)
    assert (codes[300], r.status_code, r.json()["error_code"]) == (429, 429, "RATE_LIMITED")


# ---- The public side ----

def test_a_look_names_the_teams_and_reads_espn_without_a_sign_in(client, espn):
    r = client.get("/v1/guest/leagues/555")
    assert r.status_code == 200
    assert r.json()["data"] == {"league_id": 555, "name": "Corner Office", "teams": [
        {"espn_team_id": 2, "name": "Paint Beasts"}, {"espn_team_id": 4, "name": "Splash Dept."},
        {"espn_team_id": 9, "name": "Team 9"}]}
    assert espn["reads"] == [(555, "", True)]


@pytest.mark.parametrize("failure,status,code", [
    (ProviderAuthError("espn"), 403, "GUEST_LEAGUE_PRIVATE"),
    (BadRequestError("LEAGUE_NOT_FOUND", "no"), 404, "GUEST_LEAGUE_NOT_FOUND"),
    (ProviderTimeout("espn", "ESPN timed out"), 504, "PROVIDER_TIMEOUT"),
])
def test_what_a_visitor_hears_when_the_league_cant_be_read(client, espn, failure, status, code):
    espn["is"] = failure
    for r in (client.get("/v1/guest/leagues/555"),
              client.post("/v1/guest", json={"league_id": 555, "espn_team_id": 2})):
        assert (r.status_code, r.json()["error_code"]) == (status, code)


def test_a_team_that_isnt_in_the_league_starts_nothing(client, espn):
    r = client.post("/v1/guest", json={"league_id": 555, "espn_team_id": 3})
    assert (r.status_code, r.json()["error_code"]) == (404, "GUEST_TEAM_NOT_FOUND")


def test_the_key_is_never_kept_by_a_cache_and_starts_are_limited(client, monkeypatch):
    async def start(league_id, espn_team_id):
        return GuestStarted(token="cvg_new", team_id=5, idle_days=14)

    monkeypatch.setattr(guests, "start", start)
    answers = [client.post("/v1/guest", json={"league_id": 555, "espn_team_id": 2}) for _ in range(6)]
    assert [r.status_code for r in answers] == [200] * 5 + [429]
    assert answers[0].headers["cache-control"] == "no-store"
    assert answers[0].json()["data"] == {"token": "cvg_new", "team_id": 5, "idle_days": 14}


@pytest.mark.parametrize("league_id", ["0", "-4", "abc", str(2**31)])
def test_a_league_number_that_cant_be_one_never_reaches_espn(client, espn, league_id):
    assert client.get(f"/v1/guest/leagues/{league_id}").status_code == 422
    assert espn["reads"] == []
