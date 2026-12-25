"""
Integration: a guest from start to end (migration 0091) through the API, against the real tables. ESPN is
the only thing stood in for.
"""

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.rate_limit import limiter
from core.settings import settings
from cv_core.db.models.guests import Guest
from cv_core.db.models.leagues import League
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.db.saved_teams import of_an_account
from db.base import db
from db.migrate import MIGRATIONS_DIR
from services import guests, settings_flow
from services.espn_service import EspnService
from tests.api.conftest import make_test_app

pytestmark = [pytest.mark.integration]

SETTINGS = json.loads((Path(__file__).parents[1] / "fixtures" / "espn_settings_h2h_points.json").read_text())
LEAGUE = {**SETTINGS, "teams": [{"id": 2, "name": "Paint Beasts"}, {"id": 4, "name": "Splash Dept."}]}
FORWARD = (Path(MIGRATIONS_DIR) / "0091__guests.sql").read_text()


@pytest.fixture(autouse=True)
def fresh(integration_db, monkeypatch):
    # Another test takes migration 0073 back and lays it down again, over this one's function
    db.execute_sql(FORWARD)
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    limiter.reset()

    async def fetch_league(info, views, **_):
        return LEAGUE

    async def told(*_):
        raise AssertionError("a guest's team is no word to the flows")

    monkeypatch.setattr(EspnService, "fetch_league", fetch_league)
    monkeypatch.setattr(settings_flow, "team_added", told)
    yield
    limiter.reset()


@pytest.fixture
def visitor():
    app = make_test_app()
    app.dependency_overrides.clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _start(visitor, espn_team_id=2) -> dict:
    r = visitor.post("/v1/guest", json={"league_id": 555, "espn_team_id": espn_team_id})
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _as(started: dict) -> dict:
    return {"Authorization": f"Bearer {started['token']}"}


def _account(n: int) -> Team:
    user = User.create(email=f"guests{n}@courtvision.dev", clerk_user_id=f"user_guests_{n}", created_at=datetime.now())
    info = {"provider": "espn", "league_id": 555, "team_name": f"Theirs {n}", "year": settings.espn_year}
    return Team.create(user_id=user.user_id, team_identifier=f"555Theirs {n}", league_info=json.dumps(info))


def _looks_due() -> list[list[int]]:
    rows = db.execute_sql("SELECT keys FROM ops.events WHERE kind = 'pre_game.due' ORDER BY id").fetchall()
    return [keys.get("teams") for (keys,) in rows]


def test_a_guest_from_the_link_to_goodbye(visitor):
    started = _start(visitor)
    assert started["token"].startswith("cvg_") and started["idle_days"] == 14

    # Their one team, in its league, with the league's own scoring
    [team] = visitor.get("/v1/internal/teams/", headers=_as(started)).json()["data"]
    assert (team["team_id"], team["league_info"]["team_name"], team["league_info"]["espn_team_id"]) == (
        started["team_id"], "Paint Beasts", 2)
    assert team["league_info"]["has_espn_credentials"] is False
    assert team["league"]["settings_synced"] is True

    # Only the key's hash is kept, on a user no account can ever be linked to
    row = Guest.get()
    assert row.token_hash == hashlib.sha256(started["token"].encode()).hexdigest()
    user = User.get_by_id(row.user_id)
    assert user.clerk_user_id is None and user.email.endswith("@guest.invalid")

    # Reads only
    r = visitor.request("DELETE", "/v1/internal/teams/remove", params={"team_id": started["team_id"]}, headers=_as(started))
    assert (r.status_code, r.json()["error_code"]) == (403, "GUEST_NEEDS_ACCOUNT")

    assert visitor.request("DELETE", "/v1/internal/guest", headers=_as(started)).status_code == 200
    assert (User.select().count(), Team.select().count(), Guest.select().count()) == (0, 0, 0)
    r = visitor.get("/v1/internal/teams/", headers=_as(started))
    assert (r.status_code, r.json()["error_code"]) == (401, "GUEST_EXPIRED")


def test_two_guests_of_one_team_each_have_their_own(visitor):
    first, second = _start(visitor), _start(visitor)
    assert first["team_id"] != second["team_id"]
    assert League.select().count() == 1
    r = visitor.get(f"/v1/internal/teams/{first['team_id']}/league", headers=_as(second))
    assert (r.status_code, r.json()["error_code"]) == (404, "TEAM_NOT_FOUND")
    assert visitor.get(f"/v1/internal/teams/{first['team_id']}/league", headers=_as(first)).status_code == 200


def test_a_guest_starts_nothing_in_the_background(visitor):
    started = _start(visitor)
    assert _looks_due() == []
    theirs = _account(1)
    assert _looks_due() == [[theirs.team_id]]       # an account's team still does
    everyone = [t for (t,) in Team.select(Team.team_id).order_by(Team.team_id).tuples()]
    accounts = [t for (t,) in Team.select(Team.team_id).where(of_an_account()).tuples()]
    assert (everyone, accounts) == ([started["team_id"], theirs.team_id], [theirs.team_id])


def test_a_key_in_use_lives_on_and_an_idle_one_ends(visitor):
    staying, leaving = _start(visitor), _start(visitor, 4)
    account = _account(1)
    now = datetime.now(timezone.utc)
    Guest.update(last_used_at=now - guests.IDLE + timedelta(hours=1)).execute()
    assert visitor.get("/v1/internal/teams/", headers=_as(staying)).status_code == 200
    assert guests.drop_idle() == 0

    # An hour and a bit later: the one who came back has two more weeks
    Guest.update(last_used_at=Guest.last_used_at - timedelta(hours=2)).execute()
    assert visitor.get("/v1/internal/teams/", headers=_as(leaving)).status_code == 401
    assert guests.drop_idle() == 1
    assert visitor.get("/v1/internal/teams/", headers=_as(staying)).status_code == 200
    assert sorted(t for (t,) in Team.select(Team.team_id).tuples()) == [staying["team_id"], account.team_id]


def test_forgetting_never_reaches_an_account(visitor):
    account = _account(1)
    assert guests.forget(account.user_id_id) is False
    assert Team.select().count() == 1


def test_a_team_espn_gave_no_name_is_one_all_the_same(monkeypatch):
    async def fetch_league(info, views, **_):
        return {**SETTINGS, "teams": [{"id": 0, "name": None}]}

    monkeypatch.setattr(EspnService, "fetch_league", fetch_league)
    from db.base import start_db_runtime, stop_db_runtime

    async def start():
        start_db_runtime()
        try:
            return await guests.start(555, 0)
        finally:
            await stop_db_runtime()

    started = asyncio.run(start())
    assert json.loads(Team.get_by_id(started.team_id).league_info)["team_name"] == "Team 0"
