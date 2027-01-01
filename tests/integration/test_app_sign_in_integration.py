"""
Integration: signing in to the iPhone app (migrations 0120 and 0126) through the API, against the real tables.

The app makes a secret, its person says yes in a browser session, and the app trades the code it comes back
with, and the secret, for a key that works until it is ended.
"""

import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient

from core.rate_limit import limiter
from cv_core.db.models.users import User
from db.base import db, run_db
from db.models.app_sign_in import AppSignIn
from db.models.cv_sign_in import CvToken
from services.accounts import app_sign_in, cv_sign_in
from tests.api.conftest import make_test_app
from tests.integration.test_cv_sign_in_integration import _browser, _user

pytestmark = [pytest.mark.integration]


@pytest.fixture(autouse=True)
def fresh(integration_db):
    db.execute_sql("TRUNCATE usr.app_sign_ins, usr.cv_logins, usr.cv_tokens RESTART IDENTITY")
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def app():
    """The app: no session, only whatever it sends."""
    api = make_test_app()
    api.dependency_overrides.clear()
    with TestClient(api, raise_server_exceptions=False) as client:
        yield client


def _yes(user: User, secret: str, name="iPhone", door="scheme") -> str:
    """The code this person's page is sent to the app with, and that it goes the way that was asked."""
    r = _browser(user).post("/v1/internal/app/sign-ins",
                            json={"challenge": app_sign_in.challenge_of(secret), "name": name, "door": door})
    address, query = r.json()["data"]["return_to"].split("?")
    assert address == {"scheme": "visionapp://signed-in", "link": "https://www.courtvision.dev/app/signed-in"}[door]
    return parse_qs(query)["code"][0]


def _trade(app, code: str, secret: str):
    return app.post("/v1/app/key", json={"code": code, "secret": secret})


def _signed_in(app, user: User, name="iPhone", door="scheme") -> str:
    secret = secrets.token_urlsafe(32)
    return _trade(app, _yes(user, secret, name, door), secret).json()["data"]["key"]


def _me(app, key: str):
    return app.get("/v1/internal/app/me", headers={"Authorization": f"Bearer {key}"})


def test_a_sign_in_from_start_to_sign_out(app):
    person, secret = _user(1), secrets.token_urlsafe(32)
    code = _yes(person, secret, "Wemby's\niPhone")
    # Neither the code nor the secret is anywhere in the row
    kept = AppSignIn.get()
    assert kept.code_hash == hashlib.sha256(code.encode()).hexdigest()
    assert secret not in (kept.challenge, kept.name)

    key = _trade(app, code, secret).json()["data"]["key"]
    assert key.startswith("cva_")
    row = CvToken.get()
    assert (row.kind, row.name, row.token_hash) == ("app", "Wemby's iPhone", hashlib.sha256(key.encode()).hexdigest())
    assert AppSignIn.select().count() == 0
    assert _trade(app, code, secret).status_code == 401

    me = _me(app, key)
    assert me.status_code == 200
    assert (me.json()["data"]["email"], me.json()["data"]["name"]) == (person.email, "Wemby's iPhone")
    assert app.get("/v1/internal/teams/", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    # Its own row in the list of what is signed in, and a route the app has no screen for
    phones = app.get("/v1/internal/app/phones", headers={"Authorization": f"Bearer {key}"})
    assert (phones.status_code, [p["name"] for p in phones.json()["data"]]) == (200, ["Wemby's iPhone"])
    assert app.get("/v1/internal/teams/21/lineup/plan", headers={"Authorization": f"Bearer {key}"}).status_code == 403

    assert app.delete("/v1/internal/app/me", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert _me(app, key).json()["error_code"] == "APP_KEY_INVALID"


@pytest.mark.parametrize("door,answer", [("scheme", (403, "APP_KEY_READ_ONLY")), ("link", (404, "TEAM_NOT_FOUND"))])
def test_only_a_key_that_came_by_the_link_moves(app, door, answer):
    """An app that claims our scheme has a secret of its own and trades its code as ours would: it reads, and that is all.
    With the other key it is the team that is looked for, and there is none here."""
    key = _signed_in(app, _user(1), door=door)
    assert CvToken.get().may_move is (door == "link")
    assert _me(app, key).json()["data"]["may_move"] is (door == "link")
    r = app.post("/v1/internal/teams/7/lineup/moves", headers={"Authorization": f"Bearer {key}"}, json={})
    assert (r.status_code, r.json()["error_code"]) == answer


def test_what_a_code_is_good_for_is_settled_as_it_is_made(app):
    """Asking for the link too, with the same secret, doesn't make more of the code that went by the scheme."""
    person, secret = _user(1), secrets.token_urlsafe(32)
    by_scheme, by_link = _yes(person, secret), _yes(person, secret, door="link")
    assert by_scheme != by_link
    assert _trade(app, by_link, secrets.token_urlsafe(32)).status_code == 401
    r = app.post("/v1/app/key", json={"code": by_scheme, "secret": secret, "door": "link", "may_move": True})
    assert _me(app, r.json()["data"]["key"]).json()["data"]["may_move"] is False


def test_the_keys_from_before_only_read(app):
    """A phone of a build before 0126, and a terminal: the column's default is what they are."""
    person = _user(1)
    db.execute_sql("INSERT INTO usr.cv_tokens (user_id, token_hash, name, kind) VALUES (%s, %s, 'iPhone', 'app')",
                   (person.user_id, hashlib.sha256(b"cva_old").hexdigest()))
    assert _me(app, "cva_old").json()["data"]["may_move"] is False
    cv_sign_in.issue(person.user_id, "laptop", "terminal", "cvt_")
    assert not CvToken.select().where(CvToken.may_move).exists()


def test_a_caught_code_is_worth_nothing_and_is_spent(app):
    secret = secrets.token_urlsafe(32)
    code = _yes(_user(1), secret)
    assert _trade(app, code, secrets.token_urlsafe(32)).json()["error_code"] == "APP_SIGN_IN_EXPIRED"
    assert _trade(app, code, secret).status_code == 401
    assert CvToken.select().count() == 0


def test_an_expired_code_is_gone(app):
    person, secret = _user(1), secrets.token_urlsafe(32)
    code = _yes(person, secret)
    AppSignIn.update(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)).execute()
    assert _trade(app, code, secret).status_code == 401
    # One nobody came back with is cleared by the next sign-in
    _yes(person, secret)
    AppSignIn.update(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)).execute()
    _yes(person, secret)
    assert AppSignIn.select().count() == 1


def test_two_trades_at_once_get_one_key(app):
    secret = secrets.token_urlsafe(32)
    code = _yes(_user(1), secret)

    async def together():
        return await asyncio.gather(*(run_db("app.trade", app_sign_in.trade, code, secret) for _ in range(4)))

    assert len([key for key in asyncio.run(together()) if key]) == 1
    assert CvToken.select().count() == 1


def test_the_account_lists_its_phones_apart_from_its_terminals(app):
    person, other = _user(1), _user(2)
    first, second = _signed_in(app, person, "old"), _signed_in(app, person, "new")
    theirs = _signed_in(app, other, "theirs")
    cv_sign_in.issue(person.user_id, "laptop", "terminal", "cvt_")
    browser = _browser(person)

    phones = browser.get("/v1/internal/app/phones").json()["data"]
    assert [p["name"] for p in phones] == ["new", "old"]
    assert "cva_" not in str(phones)
    terminals = browser.get("/v1/internal/cv/terminals").json()["data"]
    assert [t["name"] for t in terminals] == ["laptop"]

    # A phone isn't ended as a terminal, a terminal isn't ended as a phone, and nobody ends another's
    assert browser.delete(f"/v1/internal/cv/terminals/{phones[0]['id']}").status_code == 404
    assert browser.delete(f"/v1/internal/app/phones/{terminals[0]['id']}").status_code == 404
    their_id = _browser(other).get("/v1/internal/app/phones").json()["data"][0]["id"]
    assert browser.delete(f"/v1/internal/app/phones/{their_id}").status_code == 404
    assert _me(app, theirs).status_code == 200

    assert browser.delete(f"/v1/internal/app/phones/{phones[0]['id']}").status_code == 200
    assert _me(app, second).status_code == 401
    assert _me(app, first).status_code == 200


def test_a_phone_goes_with_its_account(app):
    person = _user(1)
    key = _signed_in(app, person)
    _yes(person, secrets.token_urlsafe(32))
    User.delete().where(User.user_id == person.user_id).execute()
    assert _me(app, key).status_code == 401
    assert AppSignIn.select().count() == 0
