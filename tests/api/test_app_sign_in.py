"""The iPhone app's routes (api/v1/public/app_sign_in.py, api/v1/internal/app_sign_in.py) and where its key is
taken (api.deps.signed_in_user). The flow against the real tables is in
tests/integration/test_app_sign_in_integration.py."""

import inspect

import pytest
from fastapi.testclient import TestClient

from api import deps
from core import app_keys
from core.rate_limit import limiter
from cv_core.errors import NotFoundError
from services.accounts import app_sign_in, cv_sign_in
from services.accounts.cv_sign_in import CvUser
from services.dime.agent_service import AgentService
from tests.api.conftest import make_test_app
from tests.api.test_cv_sign_in import _filled, _internal_routes

pytestmark = [pytest.mark.api]

BEARER = {"Authorization": "Bearer cva_of-a-phone"}
MOVER = {"Authorization": "Bearer cva_that-may-move"}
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
    """A client whose every call goes through the real sign-in check, with a good key: one that only reads, or one that
    may move too."""
    keys = {"cva_of-a-phone": False, "cva_that-may-move": True}
    monkeypatch.setattr(cv_sign_in, "user_of", lambda key: CvUser(token_id=5, user_id=11, clerk_user_id="user_11",
                                                                  may_move=keys[key]) if key in keys else None)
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


READS = [
    "DELETE /v1/internal/app/me",
    "GET /v1/internal/ai/asks",
    "GET /v1/internal/ai/checkins",
    "GET /v1/internal/ai/conversations",
    "GET /v1/internal/ai/conversations/{conversation_id}",
    "GET /v1/internal/ai/notes",
    "GET /v1/internal/ai/proposals/{proposal_id}",
    "GET /v1/internal/ai/timeline",
    "GET /v1/internal/ai/usage",
    "GET /v1/internal/app/me",
    "GET /v1/internal/app/phones",
    "GET /v1/internal/connections/",
    "GET /v1/internal/cv/terminals",
    "GET /v1/internal/drafts",
    "GET /v1/internal/drafts/{session_id}",
    "GET /v1/internal/drafts/{session_id}/board",
    "GET /v1/internal/drafts/{session_id}/dime",
    "GET /v1/internal/drafts/{session_id}/recap",
    "GET /v1/internal/teams/{team_id}/league",
    "GET /v1/internal/matchups/live/{team_id}",
    "GET /v1/internal/matchups/past-weeks/{team_id}",
    "GET /v1/internal/matchups/upcoming-weeks/{team_id}",
    "GET /v1/internal/notifications/preferences",
    "GET /v1/internal/notifications/push",
    "GET /v1/internal/notifications/team-preferences",
    "GET /v1/internal/streamers/breakout",
    "GET /v1/internal/teams/",
    "GET /v1/internal/teams/overview",
    "GET /v1/internal/teams/{team_id}/activity",
    "GET /v1/internal/teams/{team_id}/holds",
    "GET /v1/internal/teams/{team_id}/league/projections",
    "GET /v1/internal/teams/{team_id}/league/trades",
    "GET /v1/internal/teams/{team_id}/league/values",
    "GET /v1/internal/teams/{team_id}/lineup",
    "GET /v1/internal/teams/{team_id}/move-outcomes",
    "GET /v1/internal/teams/{team_id}/pickups",
    "GET /v1/internal/teams/{team_id}/player-lines",
    "GET /v1/internal/teams/{team_id}/protections",
    "GET /v1/internal/teams/{team_id}/stream-lanes",
    "POST /v1/internal/teams/{team_id}/desk",
    "POST /v1/internal/teams/{team_id}/desk/market",
    "POST /v1/internal/teams/{team_id}/league/moves/test",
]
MOVES = [
    "DELETE /v1/internal/teams/{team_id}/holds/{hold_id}",
    "DELETE /v1/internal/teams/{team_id}/pickups/{pickup_id}",
    "DELETE /v1/internal/teams/{team_id}/protections/{player_id}",
    "DELETE /v1/internal/teams/{team_id}/stream-lanes/{lane_id}",
    "PATCH /v1/internal/teams/{team_id}/stream-lanes/{lane_id}",
    "POST /v1/internal/teams/{team_id}/holds",
    "POST /v1/internal/teams/{team_id}/lineup/moves",
    "POST /v1/internal/teams/{team_id}/lineups",
    "POST /v1/internal/teams/{team_id}/pickups",
    "POST /v1/internal/teams/{team_id}/roster/transactions",
    "POST /v1/internal/teams/{team_id}/stream-lanes",
    "POST /v1/internal/teams/{team_id}/stream-lanes/plan",
    "PUT /v1/internal/teams/{team_id}/protections/{player_id}",
]
# What a person has Dime do: the route, what it is sent, and what of Dime's service it calls
DIME = {
    "DELETE /v1/internal/ai/asks/{ask_id}": (None, "cancel_ask"),
    "DELETE /v1/internal/ai/conversations/{conversation_id}": (None, "delete"),
    "DELETE /v1/internal/ai/notes/{note_id}": (None, "delete_note"),
    "PATCH /v1/internal/ai/notes/{note_id}": ({"text": "Never drop Wembanyama"}, "edit_note"),
    "POST /v1/internal/ai/checkins": ({"team_id": 7}, "run_checkin"),
    "POST /v1/internal/ai/conversations": ({"team_id": 7}, "create"),
    "POST /v1/internal/ai/conversations/{conversation_id}/turns": ({"message": "Who should I drop?"}, "start_turn"),
    "POST /v1/internal/ai/notes": ({"kind": "plan", "text": "Never drop Wembanyama"}, "add_note"),
    "POST /v1/internal/ai/proposals/{proposal_id}/dismiss": (None, "dismiss_proposal"),
    "PUT /v1/internal/ai/asks/{ask_id}/approval": ({"approved": True}, "approve_ask"),
}
DRAFT_MOVES = [
    "DELETE /v1/internal/drafts/{session_id}",
    "DELETE /v1/internal/drafts/{session_id}/picks/{overall_pick}",
    "PATCH /v1/internal/drafts/{session_id}",
    "POST /v1/internal/drafts/{session_id}/dime/seat",
    "POST /v1/internal/drafts/{session_id}/import",
    "POST /v1/internal/drafts/{session_id}/mock/advance",
    "POST /v1/internal/drafts/{session_id}/picks",
]
# Opening a room names no room or team that somebody else could own
OPENS_A_ROOM = "POST /v1/internal/drafts"
SETTINGS = [
    "DELETE /v1/internal/app/phones/{phone_id}",
    "DELETE /v1/internal/cv/terminals/{terminal_id}",
    "PUT /v1/internal/ai/autopilot/{team_id}",
    "PUT /v1/internal/ai/settings",
    "PUT /v1/internal/notifications/preferences",
    "PUT /v1/internal/notifications/team-preferences/{team_id}",
]
ADDS_A_TEAM = [
    "GET /v1/internal/connections/{connection_id}/espn/teams",
    "POST /v1/internal/connections/espn",
    "POST /v1/internal/teams/add",
]
WRITES = [*MOVES, *DIME, *DRAFT_MOVES, OPENS_A_ROOM, *SETTINGS, *ADDS_A_TEAM]


@pytest.mark.parametrize("key,opens", [(BEARER, READS), (MOVER, READS + WRITES)], ids=["reads", "moves"])
def test_every_other_internal_route_refuses_a_good_key(phone, key, opens):
    """The whole API, route by route: a key opens what core/app_keys.py names for it and nothing more."""
    routes = _internal_routes(phone.app)
    assert len(routes) > 80, "the route walk is broken"
    opened = []
    for method, path in routes:
        if app_keys.reaches(method, _filled(path), may_move=key is MOVER):
            opened.append(f"{method} {path}")
            continue
        r = phone.request(method, _filled(path), headers=key)
        expected = {"APP_KEY_READ_ONLY"} if f"{method} {path}" in WRITES else REFUSALS
        assert r.json()["error_code"] in expected, f"{method} {path} answered {r.status_code}"
    assert sorted(opened) == sorted(opens)


@pytest.mark.parametrize("key", [BEARER, MOVER], ids=["reads", "moves"])
@pytest.mark.parametrize("route", [r for r in READS if "/league/" in r])
def test_a_league_is_read_by_the_team_in_it(phone, monkeypatch, route, key):
    """Team's reads take either key, the trade that is only tested too, and look whose team it is."""
    asked = []
    monkeypatch.setattr("services.leagues.owned_teams._owned_team", lambda team_id, user_id: asked.append((team_id, user_id)))
    method, path = route.split()
    r = phone.request(method, _filled(path), headers=key)
    assert (r.status_code, r.json()["error_code"]) == (404, "TEAM_NOT_FOUND")
    assert asked == [(7, 11)]


@pytest.mark.parametrize("route", MOVES)
def test_a_move_is_for_the_persons_own_team(phone, monkeypatch, route):
    """Each of them takes the key, and looks whose team it is before anything else."""
    asked = []
    monkeypatch.setattr("services.leagues.owned_teams._owned_team", lambda team_id, user_id: asked.append((team_id, user_id)))
    method, path = route.split()
    r = phone.request(method, _filled(path), headers=MOVER)
    assert (r.status_code, r.json()["error_code"]) == (404, "TEAM_NOT_FOUND")
    assert asked == [(7, 11)]


@pytest.mark.parametrize("route", DIME)
def test_dime_hears_who_the_key_is_of(phone, monkeypatch, route):
    """Each of them hands Dime's service the person of the key, which looks for what is named among theirs alone."""
    body, call = DIME[route]
    takes = inspect.signature(getattr(AgentService, call))
    asked = []

    async def none_of_theirs(*args, **kwargs):
        asked.append(takes.bind(*args, **kwargs).arguments["user_id"])
        raise NotFoundError("NOT_THEIRS", "Not one of yours")

    monkeypatch.setattr(AgentService, call, none_of_theirs)
    method, path = route.split()
    r = phone.request(method, _filled(path), headers=MOVER, json=body)
    assert (r.status_code, r.json()["error_code"]) == (404, "NOT_THEIRS")
    assert asked == [11]


@pytest.mark.parametrize("route", DRAFT_MOVES)
def test_a_draft_room_is_for_the_person_who_opened_it(phone, monkeypatch, route):
    asked = []
    monkeypatch.setattr(deps, "_owned_session", lambda session_id, user_id: asked.append((session_id, user_id)))
    method, path = route.split()
    r = phone.request(method, _filled(path), headers=MOVER)
    assert (r.status_code, r.json()["error_code"]) == (404, "DRAFT_SESSION_NOT_FOUND")
    assert asked == [(7, 11)]


def test_a_team_s_settings_are_for_the_person_whose_team_it_is(phone, monkeypatch):
    """The key says who asks, and neither route saves anything for a team of somebody else's."""
    async def direct(_name, fn, *args):
        return fn(*args)

    asked = []
    monkeypatch.setattr("api.v1.internal.notifications.run_db", direct)
    monkeypatch.setattr("api.v1.internal.notifications._owns", lambda user_id, team_id: asked.append((user_id, team_id)))
    monkeypatch.setattr("services.steps.settings_flow.put", lambda *_: pytest.fail("it was saved"))
    r = phone.put("/v1/internal/notifications/team-preferences/7", headers=MOVER, json={"auto_lineup_enabled": True})
    assert (r.status_code, r.json()["status"]) == (200, "not_found")
    assert asked == [(11, 7)]


def test_an_espn_account_and_its_teams_are_added_to_the_person_whose_key_it_is(phone, monkeypatch):
    """The key alone says for whom: none of the three takes a user from the request."""
    from cv_core.errors import BadRequestError
    from services.accounts.connection_service import ConnectionService
    from services.leagues.team_service import TeamService

    asked = []

    def stops(name):
        async def call(user_id, *_):
            asked.append((name, user_id))
            raise BadRequestError("FAR_ENOUGH", "The route reached its service")
        return staticmethod(call)

    monkeypatch.setattr(ConnectionService, "connect_espn", stops("connect"))
    monkeypatch.setattr(ConnectionService, "espn_teams", stops("list"))
    monkeypatch.setattr(TeamService, "add_team", stops("add"))
    league = {"provider": "espn", "league_id": 1111111, "team_name": "Alpha", "year": 2027, "espn_connection_id": 3}
    answers = [
        phone.post("/v1/internal/connections/espn", headers=MOVER, json={"espn_s2": "AEB", "swid": "{A}", "user_id": 12}),
        phone.get("/v1/internal/connections/3/espn/teams", headers=MOVER, params={"user_id": 12}),
        phone.post("/v1/internal/teams/add", headers=MOVER, json={"league_info": league, "user_id": 12}),
    ]
    assert [r.json()["error_code"] for r in answers] == ["FAR_ENOUGH"] * 3
    assert asked == [("connect", 11), ("list", 11), ("add", 11)]


def test_a_key_that_only_reads_is_told_how_to_get_one_that_moves(phone, monkeypatch):
    monkeypatch.setattr("services.leagues.owned_teams._owned_team", lambda *_: pytest.fail("it got past the key"))
    r = phone.post("/v1/internal/teams/7/lineup/moves", headers=BEARER)
    assert (r.status_code, r.json()["error_code"]) == (403, "APP_KEY_READ_ONLY")
    assert r.json()["message"] == "Sign in again on this phone to make moves and change settings."


def test_the_app_maps_crawl_writes_nothing_with_the_key_either(phone):
    for method, path in (("DELETE", "/v1/internal/app/me"), ("POST", "/v1/internal/teams/7/lineup/moves")):
        r = phone.request(method, path, headers={**MOVER, "X-App-Map-Crawl": "1"})
        assert (r.status_code, r.json()["error_code"]) == (403, "APP_MAP_READ_ONLY")


@pytest.mark.parametrize("asked,door", [({}, "scheme"), ({"door": "scheme"}, "scheme"), ({"door": "link"}, "link")])
def test_saying_yes_sends_the_page_to_the_app(signed_in, no_db, monkeypatch, asked, door):
    """The website from before there were two ways names none, and goes back by the scheme."""
    allowed = []

    def allow(*args):
        allowed.append(args)
        return "the-apps-address?code=cvc_x"

    monkeypatch.setattr(app_sign_in, "allow", allow)
    r = signed_in.post("/v1/internal/app/sign-ins", json={"challenge": CHALLENGE, "name": "iPhone", **asked})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["data"] == {"return_to": "the-apps-address?code=cvc_x"}
    assert allowed == [(11, CHALLENGE, "iPhone", door)]


@pytest.mark.parametrize("door", ["", "https", "https://evil.example/signed-in", None, ["link"]])
def test_a_way_back_that_isnt_one_of_ours_is_refused(signed_in, no_db, monkeypatch, door):
    monkeypatch.setattr(app_sign_in, "allow", lambda *_: pytest.fail("no code is made for it"))
    r = signed_in.post("/v1/internal/app/sign-ins", json={"challenge": CHALLENGE, "door": door})
    assert r.status_code == 422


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
