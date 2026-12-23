"""
What the terminal reads (services/terminal_reads.py) over the test app: `GET /v1/internal/terminal/{id}/...`
for a team, `GET /v1/terminal/...` outside one and `POST /v1/week/sample/terminal/...` for the demo. The
week and the features service are stood in for. What is checked: what each command asks of the service,
that its answer comes back, and that an ask out of shape reads nothing.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from typestry import features

from core.errors import ServiceUnavailableError
from schemas.common import ApiStatus
from schemas.daily_actions import DailyAction, DailyActionPlayer, DailyActionsData, DailyActionsResp
from schemas.games import GameInfo, GamesOnDateData, GamesOnDateResp
from schemas.lineup_editor import LineupState
from schemas.scheduled_pickup import ScheduledPickupListData, ScheduledPickupListResp
from services import terminal_reads, week_desk
from services.sample_week import desk as sample_desk
from tests.features_standin import no_service, serve, whole

BODY = {"week": {"matchup_period": 10, "days": [{"day_index": 0, "date": "2026-12-22", "day_type": "today"}]},
        "live": None, "matchup": None, "boards": [None], "today_day": None, "verdicts": []}


@pytest.fixture
def owned(monkeypatch):
    from api import deps
    from services import user_sync_service
    user = MagicMock(); user.user_id = 42
    monkeypatch.setattr(user_sync_service.UserSyncService, "get_or_create_user", staticmethod(lambda c, e: user))
    monkeypatch.setattr(deps, "ensure_team_owned", lambda team_id, user_id: SimpleNamespace(team_id=7, user_id_id=42))


@pytest.fixture
def week(monkeypatch):
    seen = SimpleNamespace(reads=[], strict=[], pools=0, no_pool=False, now=week_desk.Week(body=BODY, read_at=1, history=[], boards_id="b1"))

    async def read(team, how, *, strict=False):
        seen.reads.append(how)
        seen.strict.append(strict)
        if isinstance(seen.now, Exception):
            raise seen.now
        return seen.now

    async def facts(team, week, ask, pool=()):
        return {"protected": [1]}

    async def pool(team, day):
        seen.pools += 1
        if seen.no_pool:
            raise ServiceUnavailableError("ESPN_DOWN", "ESPN is down")
        assert day is None, "a day's free agents are found among the week's"
        return {"id": "p1", "rows": [{"player_id": 9, "team": "SAS"}]}

    async def games(on):
        game = GameInfo(game_id="1", game_date=on.isoformat(), home_team="SAS", away_team="LAL", status="scheduled")
        return GamesOnDateResp(status=ApiStatus.SUCCESS, message="", data=GamesOnDateData(
            date=on.isoformat(), games=[game], count=1))

    async def pickups(team):
        return ScheduledPickupListResp(status=ApiStatus.SUCCESS, message="", data=ScheduledPickupListData())

    monkeypatch.setattr(week_desk, "_week", read)
    monkeypatch.setattr(week_desk, "_facts", facts)
    monkeypatch.setattr(week_desk, "_pool", pool)
    monkeypatch.setattr(terminal_reads.GamesService, "get_games_on_date", staticmethod(games))
    monkeypatch.setattr(terminal_reads.ScheduledPickupService, "list_for_team", staticmethod(pickups))
    return seen


def player(name):
    return DailyActionPlayer(player_id=1, name=name, team="SAS")


def move(kind, name, other=None):
    return DailyAction(id=kind, kind=kind, title=name, player=player(name), counterpart=other and player(other))


def echo(payload):
    """An empty answer to the ask, under its own word; a night's games say which night."""
    return whole(features.TerminalRead, {k: v for k, v in payload["ask"].items() if k in ("what", "date")})


@pytest.mark.api
@pytest.mark.parametrize("path, ask, read", [
    ("matchup?day=2", {"what": "matchup", "day": 2}, "lineup"),
    ("fa?day=3&pos=C&n=5&status=waivers",
     {"what": "free_agents", "day": 3, "pos": "C", "n": 5, "status": "waivers"}, "lineup"),
    ("roster?them=true", {"what": "roster", "them": True}, "lineup"),
    ("games?when=2026-12-22", {"what": "games", "date": "2026-12-22"}, "live"),
    ("pickups", {"what": "pickups"}, "lineup"),
])
def test_each_command_asks_the_service_for_its_read(authed_client, owned, week, monkeypatch, path, ask, read):
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    r = authed_client.get(f"/v1/internal/terminal/7/{path}", params=None)
    assert r.status_code == 200, r.text
    sent = asked[0][1]
    assert sent["ask"] == ask and sent["week"] == BODY and sent["desk"] == {"protected": [1]} and sent["tz"] is None
    assert week.strict == [ask["what"] in ("matchup", "free_agents", "roster")]
    assert week.reads == [read] and week.pools == (1 if ask["what"] == "free_agents" else 0)
    assert r.json()["data"]["what"] == ask["what"] and "ms" not in r.json()["data"]


@pytest.mark.api
def test_a_matchup_says_the_chance_to_win_and_how_old_it_is(authed_client, owned, week, monkeypatch):
    async def chance(team, week):
        return 0.62
    monkeypatch.setattr(terminal_reads, "_chance", chance)
    serve(monkeypatch, {features.TERMINAL_READ: echo})
    data = authed_client.get("/v1/internal/terminal/7/matchup?tz=America/Chicago").json()["data"]
    assert data["chance"] == 0.62 and data["age"] > 1_000_000


@pytest.fixture
def actions(monkeypatch):
    board = LineupState(provider="espn", team_name="Paint Beasts", roster_version="1", fetched_at="2026-12-23T12:00:00Z")
    found = SimpleNamespace(data=DailyActionsData(
        lineup=board, nba_date="2026-12-23", adds_blocked="Every add is used (7 of 7)"))

    async def league(team):
        return SimpleNamespace(team_name="Paint Beasts")

    async def read(team, league_info):
        return DailyActionsResp(status=ApiStatus.SUCCESS, message="Not on Yahoo", data=found.data)
    monkeypatch.setattr(terminal_reads, "load_owned_league_info", league)
    monkeypatch.setattr(terminal_reads.DailyActionsService, "read", staticmethod(read))
    return found


@pytest.mark.api
def test_today_is_the_desks_own_list(authed_client, owned, week, actions):
    r = authed_client.get("/v1/internal/terminal/7/today")
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"day": "Wed 12/23", "moves": [], "idle": [], "no_pool": False,
                                "adds_blocked": "Every add is used (7 of 7)"}
    assert week.reads == [], "the list reads its own board"
    actions.data = DailyActionsData(write_blocked_reason="provider_not_supported")
    r = authed_client.get("/v1/internal/terminal/7/today")
    assert r.json()["data"] is None and r.json()["message"] == "Not on Yahoo"


@pytest.mark.api
@pytest.mark.parametrize("path", ["today?tz=Mars/Olympus", "matchup?day=14", "fa?n=0", "fa?n=51", "fa?status=mine", "news?n=31",
                                  "roster?tz=Mars/Olympus", "matchup?tz=Mars/Olympus", "games?when=someday"])
def test_an_ask_out_of_shape_reads_nothing(authed_client, owned, week, monkeypatch, path):
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    assert authed_client.get(f"/v1/internal/terminal/7/{path}").status_code in (400, 422)
    assert week.reads == [] and asked == []


@pytest.mark.api
def test_what_cant_be_answered_is_said_in_the_services_words(authed_client, owned, week, monkeypatch):
    def refuse(payload):
        request = httpx.Request("POST", f"http://features.test:8080{features.TERMINAL_READ.path}")
        body = {"code": "WEEK_BAD_ASK", "error": "Mon 12/21 is already played"}
        raise httpx.HTTPStatusError("422", request=request, response=httpx.Response(422, json=body, request=request))
    serve(monkeypatch, {features.TERMINAL_READ: refuse})
    r = authed_client.get("/v1/internal/terminal/7/fa?day=0")
    assert r.status_code == 400 and r.json()["message"] == "Mon 12/21 is already played"

    no_service(monkeypatch)
    r = authed_client.get("/v1/internal/terminal/7/roster")
    assert r.status_code == 503 and r.json()["error_code"] == "WEEK_UNAVAILABLE"


@pytest.mark.api
def test_a_team_with_no_matchup_has_games_and_nothing_else(authed_client, owned, week, monkeypatch):
    week.now = week_desk.NoWeek(ApiStatus.SUCCESS, "No current matchup found")
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    r = authed_client.get("/v1/internal/terminal/7/roster")
    assert r.json()["data"] is None and r.json()["message"] == "No current matchup found" and asked == []
    r = authed_client.get("/v1/internal/terminal/7/games?when=2026-12-22")
    assert r.json()["data"]["date"] == "2026-12-22" and asked[0][1]["week"] == {}


@pytest.mark.api
def test_a_bye_is_a_bye_when_the_search_fails(authed_client, owned, week, monkeypatch):
    week.no_pool = True
    serve(monkeypatch, {features.TERMINAL_READ: echo})
    assert authed_client.get("/v1/internal/terminal/7/fa").status_code == 503
    week.now = week_desk.NoWeek(ApiStatus.SUCCESS, "No current matchup found")
    r = authed_client.get("/v1/internal/terminal/7/fa")
    assert r.status_code == 200 and r.json()["message"] == "No current matchup found"


@pytest.mark.api
def test_a_lineup_espn_wont_give_now_is_never_an_old_one(authed_client, owned, week, monkeypatch):
    week.now = week_desk.team_week.LineupUnread()
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    r = authed_client.get("/v1/internal/terminal/7/roster")
    assert r.status_code == 503 and r.json()["message"] == week_desk.LINEUP_UNREAD and asked == []


@pytest.mark.api
def test_the_nights_games_need_no_team(client, week, monkeypatch):
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    r = client.get("/v1/terminal/games?when=12/25&tz=America/Chicago")
    assert r.status_code == 200, r.text
    assert asked[0][1]["week"] == {} and asked[0][1]["tz"] == "America/Chicago" and week.reads == []
    assert asked[0][1]["games"][0]["home_team"] == "SAS"


# ---- the demo ----


@pytest.mark.api
@pytest.mark.parametrize("what, body, ask", [
    ("matchup", {"day": 3}, {"what": "matchup", "day": 3}),
    ("fa", {"n": 5}, {"what": "free_agents", "day": None, "pos": None, "n": 5, "status": None}),
    ("roster", {}, {"what": "roster", "them": False}),
    ("games", {}, {"what": "games", "date": "2026-11-10"}),
    ("pickups", {}, {"what": "pickups"}),
])
def test_the_sample_team_is_read_as_a_real_one(client, monkeypatch, what, body, ask):
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    r = client.post(f"/v1/week/sample/terminal/{what}", json=body)
    assert r.status_code == 200, r.text
    sent = asked[0][1]
    assert sent["ask"] == ask and sent["week"]["week"]["days"][1]["date"] == "2026-11-10"
    assert bool(sent["pool"]) == (what == "fa")
    if what == "games":
        assert {g["status"] for g in sent["games"]} == {"scheduled", "in_progress", "final"}


@pytest.mark.api
def test_the_sample_teams_day_names_the_commands(client, monkeypatch):
    found = [move("ir_in", "Tyrese Maxey"), move("add_drop", "Ausar Thompson", other="Walker Kessler")]

    async def actions(ask):
        return DailyActionsResp(status=ApiStatus.SUCCESS, message="", data=DailyActionsData(nba_date="2026-11-10", actions=found))
    monkeypatch.setattr(sample_desk, "actions", actions)
    r = client.post("/v1/week/sample/terminal/today", json={"tz": "America/Chicago"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["day"] == "Tue 11/10" and [m["write"] for m in data["moves"]] == [None, None]
    assert [m["player"]["name"] for m in data["moves"]] == ["Tyrese Maxey", "Ausar Thompson"]


@pytest.mark.api
def test_the_sample_team_reads_after_what_was_sent(client, monkeypatch):
    asked = serve(monkeypatch, {features.TERMINAL_READ: echo})
    pippen, murray = 4397077, 4594327
    sent = [{"do": "pickup", "add": pippen, "drop": murray, "day": 3}]
    r = client.post("/v1/week/sample/terminal/pickups", json={"sent": sent})
    assert r.status_code == 200, r.text
    assert [p["add"]["player_id"] for p in asked[0][1]["pickups"]] == [pippen]
    assert client.post("/v1/week/sample/terminal/news", json={}).status_code == 422
