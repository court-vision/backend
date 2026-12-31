"""
Signing in to cv, the terminal as a program of its own.

The shape is OAuth's device flow (RFC 8628). `cv login` starts a login and gets two codes: a short
one the person reads, and a long one only the terminal knows. The person approves the short one on
Court Vision, signed in there, and the terminal trades the long one for its token.

- The token is handed over once: trading the long code deletes the login.
- Codes and tokens are stored as hashes, but for the short code, which is worth nothing on its
  own: whoever reads it can only sign the terminal in to their own account.
- A login lives ten minutes. A token lives until it is signed out or revoked, or goes 90 days
  unused.
- What an approved token may then do is core/cv_tokens.py.

The iPhone app signs in another way (services/accounts/app_sign_in.py), and its keys are kept here beside the terminals',
told apart by `kind`: each is a device that the account's person can sign out.

Every function here is one materialized DB operation; call it through `run_db`.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from peewee import IntegrityError

from core.cv_tokens import DEVICE_PREFIX, TOKEN_PREFIX
from cv_core.errors import NotFoundError, ServiceUnavailableError
from cv_core.logging import get_logger
from db.base import db
from db.models.cv_sign_in import CvLogin, CvToken
from cv_core.db.models.users import User

log = get_logger("cv_sign_in")

LOGIN_LIVES = timedelta(minutes=10)
# How often the terminal asks whether its login was approved
POLL_SECONDS = 2
TOKEN_IDLE = timedelta(days=90)
# `last_used_at` is written at most this often: a terminal in use calls every few seconds
USED_EVERY = timedelta(minutes=5)

# No vowels, so no words, and nothing two letters could be taken for (RFC 8628, 6.1)
CODE_LETTERS = "BCDFGHJKLMNPQRSTVWXZ"
CODE_LENGTH = 8
NAME_LENGTH = 60


# What is signed in: a terminal (cv) or a phone (the app)
Kind = Literal["terminal", "app"]


@dataclass(frozen=True)
class StartedLogin:
    device_code: str
    code: str
    expires_at: datetime


@dataclass(frozen=True)
class CvUser:
    """Whose token it is, and which of theirs."""
    token_id: int
    user_id: int
    clerk_user_id: Optional[str]
    may_move: bool = False      # a phone's alone (core/app_keys.py)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(secret: str) -> str:
    # The secrets are 256 random bits, so a plain hash is enough: there is nothing to guess.
    return hashlib.sha256(secret.encode()).hexdigest()


def _new_code() -> str:
    letters = "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH))
    return f"{letters[:4]}-{letters[4:]}"


def clean_code(typed: str) -> str:
    """The code as stored, however it was typed: `wdjb mjht` is WDJB-MJHT."""
    letters = "".join(ch for ch in typed.upper() if ch.isalnum())
    return f"{letters[:4]}-{letters[4:]}" if len(letters) == CODE_LENGTH else typed[:9]


def clean_name(name: str, unnamed: str = "A terminal") -> str:
    """The device's name as the approve page shows it. It comes from whoever started the login,
    so what would break the line or reorder it is dropped."""
    words = "".join(ch if ch.isprintable() else " " for ch in name).split()
    return " ".join(words)[:NAME_LENGTH].strip() or unnamed


def _drop_stale(now: datetime) -> None:
    CvLogin.delete().where(CvLogin.expires_at <= now).execute()
    CvToken.delete().where(CvToken.last_used_at <= now - TOKEN_IDLE).execute()


# ---- The terminal's side, signed out ----

def start(name: str) -> StartedLogin:
    """A login for a terminal to show and wait on."""
    now = _now()
    _drop_stale(now)
    device_code = f"{DEVICE_PREFIX}{secrets.token_urlsafe(32)}"
    expires_at = now + LOGIN_LIVES
    for _ in range(5):
        code = _new_code()
        try:
            with db.atomic():
                CvLogin.create(device_hash=_hash(device_code), code=code, name=clean_name(name),
                               created_at=now, expires_at=expires_at)
        except IntegrityError:
            continue   # another login on its way has this code
        log.info("cv_login_started")
        return StartedLogin(device_code=device_code, code=code, expires_at=expires_at)
    raise ServiceUnavailableError("CV_LOGIN_UNAVAILABLE", "Couldn't start a login. Try again.")


def claim(device_code: str) -> tuple[str, Optional[str]]:
    """How the login stands (pending, approved, denied, expired), and its token when it was approved.

    The row is read once, locked, and everything follows from what it said: two asks at once can't
    both get a token, and an approval that lands in the middle is the next ask's answer."""
    now = _now()
    with db.atomic():
        login = (CvLogin.select()
                 .where((CvLogin.device_hash == _hash(device_code)) & (CvLogin.expires_at > now))
                 .for_update().first())
        if login is None:
            return "expired", None
        if login.status != "approved":
            return login.status, None
        login.delete_instance()
        return "approved", issue(login.user_id, login.name, "terminal", TOKEN_PREFIX)


def issue(user_id: int, name: str, kind: Kind, prefix: str, *, may_move: bool = False) -> str:
    """A new device's token, once: only its hash is kept."""
    now = _now()
    token = f"{prefix}{secrets.token_urlsafe(32)}"
    row = CvToken.create(user=user_id, token_hash=_hash(token), name=name, kind=kind, may_move=may_move,
                         created_at=now, last_used_at=now)
    log.info("cv_token_issued", user_id=user_id, cv_token_id=row.id, kind=kind, may_move=may_move)
    return token


# ---- The person's side, signed in on Court Vision ----

def _waiting(code: str) -> CvLogin:
    login = CvLogin.get_or_none((CvLogin.code == clean_code(code)) & (CvLogin.expires_at > _now()))
    if login is None:
        raise NotFoundError("CV_LOGIN_NOT_FOUND", "That code has expired or was already used. Run cv login again.")
    return login


def look_up(code: str, user_id: int) -> CvLogin:
    """The login a person is asked to approve. One somebody else answered is gone, to them."""
    login = _waiting(code)
    if login.user_id not in (None, user_id):
        raise NotFoundError("CV_LOGIN_NOT_FOUND", "That code has expired or was already used. Run cv login again.")
    return login


def answer(code: str, user_id: int, approve: bool) -> CvLogin:
    """Approve or deny a login. The first answer stands; giving the same one again changes nothing."""
    status = "approved" if approve else "denied"
    # RETURNING, not a read after: an approved login can be traded in and gone a moment later.
    answered = list(CvLogin.update(status=status, user=user_id)
                    .where((CvLogin.code == clean_code(code)) & (CvLogin.status == "pending")
                           & (CvLogin.expires_at > _now()))
                    .returning(CvLogin).execute())
    if answered:
        log.info("cv_login_answered", user_id=user_id, status=status)
        return answered[0]
    login = look_up(code, user_id)
    if login.status != status:
        raise NotFoundError("CV_LOGIN_NOT_FOUND", "That code was already answered. Run cv login again.")
    return login


def tokens(user_id: int, kind: Kind = "terminal") -> list[CvToken]:
    """The terminals, or the phones, signed in to this account, the newest first."""
    return list(CvToken.select()
                .where((CvToken.user == user_id) & (CvToken.kind == kind) & (CvToken.last_used_at > _now() - TOKEN_IDLE))
                .order_by(CvToken.created_at.desc(), CvToken.id.desc()))


def revoke(token_id: int, user_id: int, kind: Kind = "terminal") -> None:
    """Sign a terminal, or a phone, out."""
    gone = CvToken.delete().where((CvToken.id == token_id) & (CvToken.user == user_id) & (CvToken.kind == kind)).execute()
    if not gone:
        raise NotFoundError("CV_TOKEN_NOT_FOUND", f"That {'phone' if kind == 'app' else 'terminal'} is already signed out")
    log.info("cv_token_revoked", user_id=user_id, cv_token_id=token_id)


# ---- Every call a signed-in device makes ----

def user_of(token: str) -> Optional[CvUser]:
    """Whose token this is, or None for one that was revoked, went unused or never was."""
    now = _now()
    row = (CvToken.select(CvToken.id, CvToken.last_used_at, CvToken.may_move, User.user_id, User.clerk_user_id)
           .join(User)
           .where((CvToken.token_hash == _hash(token)) & (CvToken.last_used_at > now - TOKEN_IDLE))
           .first())
    if row is None:
        return None
    if row.last_used_at < now - USED_EVERY:
        CvToken.update(last_used_at=now).where(CvToken.id == row.id).execute()
    return CvUser(token_id=row.id, user_id=row.user.user_id, clerk_user_id=row.user.clerk_user_id, may_move=row.may_move)


def me(token_id: int) -> Optional[tuple[CvToken, str]]:
    """This device, and the email of the account it is signed in to."""
    row = CvToken.select(CvToken, User).join(User).where(CvToken.id == token_id).first()
    return (row, row.user.email) if row else None
