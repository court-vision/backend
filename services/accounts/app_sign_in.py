"""
Signing in to the iPhone app.

The shape is OAuth's for an app on a phone (RFC 8252 and 7636). The app makes a secret, opens Court Vision's
page in the system's sign-in sheet with the secret's hash (the challenge), and the person, signed in there,
says yes. The page gets a code and goes to the app's own address with it. The app trades the code and its
secret for a key.

- A code on its own is worth nothing: whoever catches it on the way lacks the secret.
- A code is good once, for two minutes, whether or not the secret that comes with it is right.
- Codes and keys are stored as hashes.
- The keys are in usr.cv_tokens with cv's, and end the same way (services/accounts/cv_sign_in.py): signed out, ended
  from the account, or 90 days unused. What a key may do is core/app_keys.py.

Every function here is one materialized DB operation; call it through `run_db`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from core.app_keys import CODE_PREFIX, TOKEN_PREFIX
from cv_core.logging import get_logger
from db.base import db
from db.models.app_sign_in import AppSignIn
from services.accounts import cv_sign_in

log = get_logger("app_sign_in")

# From the yes to the trade is one redirect.
CODE_LIVES = timedelta(minutes=2)
# The app's own address, which only the sheet it opened hands back to it. It names no sport: one app holds them all.
RETURN_ADDRESS = "visionapp://signed-in"


def _hash(secret: str) -> str:
    # The codes are 256 random bits, so a plain hash is enough: there is nothing to guess.
    return hashlib.sha256(secret.encode()).hexdigest()


def challenge_of(secret: str) -> str:
    """RFC 7636's S256."""
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()).rstrip(b"=").decode()


def allow(user_id: int, challenge: str, name: str) -> str:
    """The person said yes. Answers with the code for the app that made this challenge."""
    now = datetime.now(timezone.utc)
    AppSignIn.delete().where(AppSignIn.expires_at <= now).execute()
    code = f"{CODE_PREFIX}{secrets.token_urlsafe(32)}"
    AppSignIn.create(user=user_id, code_hash=_hash(code), challenge=challenge,
                     name=cv_sign_in.clean_name(name, "iPhone"), created_at=now, expires_at=now + CODE_LIVES)
    log.info("app_sign_in_allowed", user_id=user_id)
    return code


def trade(code: str, secret: str) -> Optional[str]:
    """The app's key for a code and the secret behind it, or None for a pair that is no good.

    The code is spent by the first try, right or wrong, so there is no second guess at its secret. The delete is
    also the read: two tries at once can't both get it."""
    with db.atomic():
        spent = list(AppSignIn.delete().where(AppSignIn.code_hash == _hash(code))
                     .returning(AppSignIn).execute())
        if not spent:
            return None
        asked = spent[0]
        if asked.expires_at <= datetime.now(timezone.utc):
            return None
        if not hmac.compare_digest(asked.challenge, challenge_of(secret)):
            log.warning("app_sign_in_wrong_secret", user_id=asked.user_id)
            return None
        return cv_sign_in.issue(asked.user_id, asked.name, "app", TOKEN_PREFIX)
