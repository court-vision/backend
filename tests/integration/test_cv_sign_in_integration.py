"""
Integration: signing in to cv (migration 0080) through the API, against the real tables.

A terminal starts a login, its person approves it in a browser session, and the terminal trades it
for a token that works until it is revoked, logged out or left unused.
"""

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from api.deps import signed_in_user
from core.rate_limit import limiter
from db.base import db, run_db
from db.models.cv_sign_in import CvLogin, CvToken
from cv_core.db.models.users import User
from services.accounts import cv_sign_in
from tests.api.conftest import make_test_app

pytestmark = [pytest.mark.integration]


@pytest.fixture(autouse=True)
def fresh(integration_db):
    db.execute_sql("TRUNCATE usr.cv_logins, usr.cv_tokens RESTART IDENTITY")
    limiter.reset()
    yield
    limiter.reset()


def _user(n: int) -> User:
    return User.create(email=f"cv{n}@courtvision.dev", clerk_user_id=f"user_cv_{n}", created_at=datetime.now())


def _browser(user: User) -> TestClient:
    """A browser signed in as this user (Clerk's check is what the API tests cover)."""
    app = make_test_app()
    app.dependency_overrides.clear()
    app.dependency_overrides[signed_in_user] = lambda: {"clerk_user_id": user.clerk_user_id, "email": user.email}
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def cv():
    """The terminal: no session, only whatever it sends."""
    app = make_test_app()
    app.dependency_overrides.clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def _start(cv, name="mbp (macOS)") -> dict:
    return cv.post("/v1/cv/login", json={"name": name}).json()["data"]


def _claim(cv, login: dict) -> dict:
    return cv.post("/v1/cv/login/token", json={"device_code": login["device_code"]}).json()["data"]


def _me(cv, token: str):
    return cv.get("/v1/internal/cv/me", headers={"Authorization": f"Bearer {token}"})


def _signed_in(cv, user: User, name="mbp (macOS)") -> str:
    login = _start(cv, name)
    assert _browser(user).post(f"/v1/internal/cv/logins/{login['code']}/approve").status_code == 200
    return _claim(cv, login)["token"]


def test_a_login_from_start_to_log_out(cv):
    james = _user(1)
    login = _start(cv)
    assert _claim(cv, login) == {"state": "pending", "token": None}

    browser = _browser(james)
    shown = browser.get(f"/v1/internal/cv/logins/{login['code'].lower()}").json()["data"]
    assert (shown["code"], shown["name"], shown["state"]) == (login["code"], "mbp (macOS)", "pending")
    assert browser.post(f"/v1/internal/cv/logins/{login['code']}/approve").json()["data"]["state"] == "approved"

    claimed = _claim(cv, login)
    assert claimed["state"] == "approved" and claimed["token"].startswith("cvt_")
    # Only the hash is stored, and the login is spent
    assert CvToken.get().token_hash == hashlib.sha256(claimed["token"].encode()).hexdigest()
    assert CvLogin.select().count() == 0
    assert _claim(cv, login) == {"state": "expired", "token": None}

    me = _me(cv, claimed["token"])
    assert me.status_code == 200
    assert (me.json()["data"]["email"], me.json()["data"]["name"]) == (james.email, "mbp (macOS)")
    # A signed-in route the terminal uses, as that user
    teams = cv.get("/v1/internal/teams/", headers={"Authorization": f"Bearer {claimed['token']}"})
    assert teams.status_code == 200

    out = cv.delete("/v1/internal/cv/me", headers={"Authorization": f"Bearer {claimed['token']}"})
    assert out.status_code == 200
    assert _me(cv, claimed["token"]).json()["error_code"] == "CV_TOKEN_INVALID"


def test_a_denied_login_gets_nothing(cv):
    login = _start(cv)
    browser = _browser(_user(1))
    assert browser.post(f"/v1/internal/cv/logins/{login['code']}/deny").json()["data"]["state"] == "denied"
    assert _claim(cv, login) == {"state": "denied", "token": None}
    # Changing one's mind takes a new login
    assert browser.post(f"/v1/internal/cv/logins/{login['code']}/approve").status_code == 404
    assert _claim(cv, login)["state"] == "denied"


def test_the_first_person_to_answer_is_the_one_who_signs_in(cv):
    first, second = _user(1), _user(2)
    login = _start(cv)
    path = f"/v1/internal/cv/logins/{login['code']}"
    assert _browser(first).post(f"{path}/approve").status_code == 200
    assert _browser(first).post(f"{path}/approve").status_code == 200   # pressed twice
    assert _browser(second).get(path).status_code == 404
    assert _browser(second).post(f"{path}/approve").status_code == 404
    assert _browser(second).post(f"{path}/deny").status_code == 404
    assert _me(cv, _claim(cv, login)["token"]).json()["data"]["email"] == first.email


def test_an_expired_login_is_gone(cv):
    login = _start(cv)
    CvLogin.update(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)).execute()
    browser = _browser(_user(1))
    assert browser.get(f"/v1/internal/cv/logins/{login['code']}").status_code == 404
    assert browser.post(f"/v1/internal/cv/logins/{login['code']}/approve").status_code == 404
    assert _claim(cv, login) == {"state": "expired", "token": None}
    # An approved one that nobody came back for expires too
    login = _start(cv)
    browser.post(f"/v1/internal/cv/logins/{login['code']}/approve")
    CvLogin.update(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)).execute()
    assert _claim(cv, login)["state"] == "expired"
    # Starting another clears them away
    _start(cv)
    assert CvLogin.select().count() == 1
    assert CvToken.select().count() == 0


def test_two_asks_at_once_share_one_token(cv):
    login = _start(cv)
    _browser(_user(1)).post(f"/v1/internal/cv/logins/{login['code']}/approve")

    async def both():
        return await asyncio.gather(*(run_db("cv.claim_login", cv_sign_in.claim, login["device_code"]) for _ in range(4)))

    answers = asyncio.run(both())
    assert sorted(state for state, _ in answers) == ["approved", "expired", "expired", "expired"]
    assert [token is not None for state, token in answers if state == "approved"] == [True]
    assert CvToken.select().count() == 1


def test_the_account_lists_its_terminals_and_revokes_one(cv):
    james, other = _user(1), _user(2)
    laptop, desktop = _signed_in(cv, james, "laptop"), _signed_in(cv, james, "desktop")
    theirs = _signed_in(cv, other, "theirs")
    browser = _browser(james)

    listed = browser.get("/v1/internal/cv/terminals").json()["data"]
    assert [t["name"] for t in listed] == ["desktop", "laptop"]
    assert "token" not in str(listed)

    their_id = _browser(other).get("/v1/internal/cv/terminals").json()["data"][0]["id"]
    assert browser.delete(f"/v1/internal/cv/terminals/{their_id}").status_code == 404
    assert _me(cv, theirs).status_code == 200

    assert browser.delete(f"/v1/internal/cv/terminals/{listed[0]['id']}").status_code == 200
    assert _me(cv, desktop).status_code == 401
    assert _me(cv, laptop).status_code == 200
    assert browser.delete(f"/v1/internal/cv/terminals/{listed[0]['id']}").status_code == 404


def test_a_token_nobody_uses_stops_working(cv):
    james = _user(1)
    token = _signed_in(cv, james)
    # In use: the time is kept to within a few minutes, not written on every call
    old = datetime.now(timezone.utc) - timedelta(minutes=4)
    CvToken.update(last_used_at=old).execute()
    assert _me(cv, token).status_code == 200
    assert CvToken.get().last_used_at == old
    CvToken.update(last_used_at=old - timedelta(days=80)).execute()
    assert _me(cv, token).status_code == 200
    assert CvToken.get().last_used_at > old

    CvToken.update(last_used_at=datetime.now(timezone.utc) - cv_sign_in.TOKEN_IDLE).execute()
    assert _me(cv, token).status_code == 401
    assert _browser(james).get("/v1/internal/cv/terminals").json()["data"] == []
    _start(cv)
    assert CvToken.select().count() == 0


def test_a_terminal_goes_with_its_account(cv):
    james = _user(1)
    token = _signed_in(cv, james)
    User.delete().where(User.user_id == james.user_id).execute()
    assert _me(cv, token).status_code == 401
