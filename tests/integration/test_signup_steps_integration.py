"""
services/measures/signup_steps.py against the real tables: each step counts the first time somebody takes it, through the code that
does it, and never again.
"""

import json
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from metrics_client import recording

from core.rate_limit import limiter
from core.settings import settings
from cv_core import crypto
from cv_core.db.models.guests import Guest
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.common import FantasyProvider, LeagueInfo
from services.leagues import credential_service
from services.moves import lineup_editor_service
from services.measures import signup_steps
from services.leagues.espn_service import EspnService
from services.leagues.team_service import TeamService
from services.accounts.user_sync_service import UserSyncService
from tests.api.conftest import make_test_app

pytestmark = [pytest.mark.integration]

LEAGUE = {"settings": {"name": "Corner Office"}, "teams": [{"id": 2, "name": "Paint Beasts"}, {"id": 4, "name": "Splash Dept."}]}


@pytest.fixture
def user(integration_db) -> int:
    return User.create(email="steps@courtvision.dev", clerk_user_id="user_steps", created_at=datetime.now()).user_id


@pytest.fixture
def steps():
    """What was counted while a function ran."""
    def of(do, *args, **kwargs) -> list[str]:
        with recording() as points:
            do(*args, **kwargs)
        counted = [p for p in points if p["metric"] == "signup.step"]
        assert all("labels" not in p for p in counted)       # never who
        return [p["subject"] for p in counted]
    return of


def _add(user_id: int, name: str, league_id: int = 555):
    info = LeagueInfo(provider=FantasyProvider.ESPN, league_id=league_id, year=settings.espn_year, team_name=name)
    return TeamService._create_or_find(user_id, f"{league_id}{name}", info)


def test_an_account_counts_when_it_is_made(integration_db, steps):
    assert steps(UserSyncService.get_or_create_user, "user_new", "new@courtvision.dev") == [signup_steps.ACCOUNT]
    assert steps(UserSyncService.get_or_create_user, "user_new", "new@courtvision.dev") == []


def test_only_the_first_team_counts(user, steps):
    assert steps(_add, user, "Paint Beasts") == [signup_steps.TEAM]
    assert steps(_add, user, "Paint Beasts") == []          # found, not made
    assert steps(_add, user, "Splash Dept.", 556) == []


def test_only_the_first_espn_sign_in_counts(user, steps, monkeypatch):
    monkeypatch.setattr(crypto, "encrypt", lambda text: (text, 1))
    monkeypatch.setattr(crypto, "decrypt", lambda text, version: text)
    connect = credential_service.store_espn_cookies
    assert steps(connect, user, "s2", "{AAAA0000-0000-0000-0000-000000000000}") == [signup_steps.ESPN]
    assert steps(connect, user, "newer", "{AAAA0000-0000-0000-0000-000000000000}") == []
    assert steps(connect, user, "s2", "{BBBB0000-0000-0000-0000-000000000000}") == []


def test_only_the_first_move_that_espn_took_counts_and_only_one_somebody_asked_for(user, steps):
    team_id = _add(user, "Paint Beasts").team_id

    def move(source: str, status: str) -> None:
        audit_id = lineup_editor_service._audit_insert(user, team_id, date(2026, 12, 28), 70, source, [], None)
        lineup_editor_service._audit_update(audit_id, status)

    assert steps(move, "auto", "applied") == []
    assert steps(move, "manual", "rejected") == []
    assert steps(move, "manual", "applied_unverified") == [signup_steps.MOVE]
    assert steps(move, "manual", "applied") == [] and steps(move, "scheduled", "applied") == []


def test_what_goes_wrong_with_the_count_never_reaches_the_move(user, steps, monkeypatch):
    team_id = _add(user, "Paint Beasts").team_id
    monkeypatch.setattr(signup_steps, "_only_one", lambda rows: Team.raw("SELECT no such thing").execute())
    audit_id = lineup_editor_service._audit_insert(user, team_id, date(2026, 12, 28), 70, "manual", [], None)
    assert steps(lineup_editor_service._audit_update, audit_id, "applied") == []
    from db.models.roster_moves import RosterMove
    assert RosterMove.get_by_id(audit_id).status == "applied"
    assert _add(user, "Splash Dept.", 556).created and Team.select().where(Team.user_id == user).count() == 2


def test_a_guest_counts_once_a_day_and_when_they_sign_in_and_never_as_somebody_with_a_team(integration_db, monkeypatch):
    async def fetch_league(info, views, **_):
        return LEAGUE

    monkeypatch.setattr(EspnService, "fetch_league", fetch_league)
    limiter.reset()
    app = make_test_app()
    app.dependency_overrides.clear()
    with TestClient(app, raise_server_exceptions=False) as visitor, recording() as points:
        keys = [visitor.post("/v1/guest", json={"league_id": 555, "espn_team_id": team}).json()["data"]["token"]
                for team in (2, 4)]
        for key, why in zip(keys, ({}, {"signed_in": "true"})):
            answer = visitor.delete("/v1/internal/guest", params=why, headers={"Authorization": f"Bearer {key}"})
            assert answer.status_code == 200, answer.text
    limiter.reset()
    counted = [p for p in points if p["metric"] == "signup.step"]
    assert [p["subject"] for p in counted] == [signup_steps.GUEST, signup_steps.GUEST, signup_steps.SIGNED_IN]
    assert counted[0]["id"] == counted[1]["id"] and not any("labels" in p for p in counted)
    assert Guest.select().count() == 0
