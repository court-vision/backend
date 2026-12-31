"""Yahoo OAuth and token lifecycle.

OAuth state is a short-lived, HMAC-authenticated value.  It carries no secrets
and needs no process-local or shared state, so a callback may land on any API
replica.  Yahoo authorization codes are single-use, which supplies replay
protection for the callback after the signature and expiry checks pass.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from urllib.parse import urlencode

from metrics_client import in_a_row, metric

from cv_core.errors import AppError, ProviderAuthError, ServiceUnavailableError
from core.settings import settings
from services.leagues.providers.http import SignInRefused, provider_post

YAHOO_AUTH_URL = "https://api.login.yahoo.com/oauth2/request_auth"
YAHOO_TOKEN_URL = "https://api.login.yahoo.com/oauth2/get_token"
YAHOO_API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"

# What the app asks Yahoo for. Yahoo grants exactly the permission the app was
# approved for in its developer console: Court Vision holds Read (2026-09-15),
# and asking for the read/write scope (`fspt-w`) from a read-only app fails at
# the authorize step, so this changes only when that approval does. The scope
# a connection was granted is stored on its row so the write gate can read it.
YAHOO_SCOPE = "fspt-r"

SIGN_INS = metric(
    "yahoo.sign_in", "A Yahoo account connected, or a stored sign-in renewed", subject="step",
    alert=in_a_row(2, level="warning", title="Yahoo sign-ins aren't going through",
                   do="INVALID_CLIENT_SECRET or INVALID_CONSUMER_KEY: Yahoo doesn't take our app's id or secret "
                      "(YAHOO_CLIENT_ID and YAHOO_CLIENT_SECRET on Railway, against developer.yahoo.com/apps). "
                      "fantasy_not_authorized: our app has lost its access to the fantasy API. PROVIDER_...: Yahoo is "
                      "down or slow, and it passes. not_stored: our own database, and the log has it. Until then nobody "
                      "can connect Yahoo, or Yahoo teams stop loading."))
Step = Literal["connect", "renew"]

# The codes of Yahoo's token endpoint. Some are its documented ones, two we have met (2026-12-27); what it answers can
# change, so a code that isn't here is said to be another one and never passed on.
OUR_APP_REFUSED = ("INVALID_CLIENT_SECRET", "INVALID_CONSUMER_KEY", "INVALID_CLIENT", "UNAUTHORIZED_CLIENT",
                   "INVALID_REDIRECT_URI", "INVALID_INPUT", "ERROR_HANDLING_REQUEST", "SERVER_ERROR")
CODE_USED = "INVALID_AUTHORIZATION_CODE"        # the page Yahoo sends back to was opened again, or too late
SIGN_IN_ENDED = ("INVALID_REFRESH_TOKEN", "INVALID_GRANT")
# What the authorize step may answer besides `access_denied` (RFC 6749, 4.1.2.1)
OAUTH_ERRORS = ("invalid_request", "unauthorized_client", "unsupported_response_type", "invalid_scope", "server_error",
                "temporarily_unavailable")


def record_no_tokens(step: Step, exc: Exception) -> None:
    """Yahoo gave no tokens. An ended sign-in is a normal no when one is renewed (the user changed the password, or took
    the permission back). When one has just been made, any no but a used code is a sign that something is wrong."""
    if not isinstance(exc, ProviderAuthError):
        SIGN_INS.failed(exc.error_code if isinstance(exc, AppError) else type(exc).__name__, step=step)
        return
    answer = exc.answer.upper() if isinstance(exc, SignInRefused) else ""
    code = next((c for c in (*OUR_APP_REFUSED, CODE_USED, *SIGN_IN_ENDED) if c in answer), "another refusal")
    normal = code == CODE_USED if step == "connect" else code not in OUR_APP_REFUSED
    (SIGN_INS.refused if normal else SIGN_INS.failed)(code, step=step)


def record_not_authorized(error: str) -> None:
    """Yahoo sent the user back without a code. `error` came in the address, so only OAuth's own words are kept."""
    if error == "access_denied":
        SIGN_INS.refused("the user said no", step="connect")
    else:
        SIGN_INS.failed(error if error in OAUTH_ERRORS else "another error", step="connect")


# Where the callback may send the browser afterwards: a path on the frontend's
# own origin, with an optional query. The state is signed, so the value cannot
# be forged in transit, but authorize takes it from the client, so it is
# checked here before it is signed: no scheme, no host, no protocol-relative
# `//host`, no `..`, no fragment. One character class per part, no nested
# repetition, so the match is linear in the input however it is shaped.
RETURN_PATH_MAX_LENGTH = 200
_RETURN_PATH = re.compile(r"/[A-Za-z0-9_\-.~/]*(?:\?[A-Za-z0-9_\-.~=&%]*)?")


def safe_return_path(value: Optional[str]) -> Optional[str]:
    """`value` when it is a path the callback may redirect to, else None."""
    if not value or len(value) > RETURN_PATH_MAX_LENGTH:
        return None
    if value.startswith("//") or value.startswith("/\\"):
        return None
    if not _RETURN_PATH.fullmatch(value):
        return None
    if any(part == ".." for part in value.split("?", 1)[0].split("/")):
        return None
    return value


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _state_key() -> bytes:
    # The Clerk key is required in every deployment and is already managed as a
    # secret. Domain separation prevents this use from colliding with auth use.
    secret = settings.clerk_secret_key.get_secret_value()
    return hashlib.sha256(f"courtvision:yahoo-state:{secret}".encode()).digest()


class YahooOAuthService:
    @staticmethod
    def get_auth_url(user_id: str, return_to: Optional[str] = None) -> tuple[str, str]:
        """The Yahoo authorize URL and the signed state it carries.

        `return_to` is the frontend path the callback sends the browser back to
        (`safe_return_path`-checked; anything else is dropped and the callback
        uses its default). It rides in the signed state, so the callback trusts
        it without a cookie or any server-side record.
        """
        if not settings.yahoo_client_id:
            raise ServiceUnavailableError("YAHOO_NOT_CONFIGURED", "Yahoo OAuth is not configured")

        now = datetime.now(timezone.utc)
        payload = {
            "user_id": user_id,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=10)).isoformat(),
            "nonce": secrets.token_urlsafe(16),
        }
        path = safe_return_path(return_to)
        if path:
            payload["return_to"] = path
        encoded = _b64encode(json.dumps(payload, separators=(",", ":")).encode())
        signature = _b64encode(hmac.new(_state_key(), encoded.encode(), hashlib.sha256).digest())
        state = f"{encoded}.{signature}"

        params = {
            "client_id": settings.yahoo_client_id,
            "redirect_uri": settings.yahoo_redirect_uri,
            "response_type": "code",
            "scope": YAHOO_SCOPE,
            "state": state,
        }
        return f"{YAHOO_AUTH_URL}?{urlencode(params)}", state

    @staticmethod
    def validate_state(state: str) -> Optional[dict]:
        try:
            encoded, supplied = state.split(".", 1)
            expected = _b64encode(hmac.new(_state_key(), encoded.encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(supplied, expected):
                return None
            payload = json.loads(_b64decode(encoded))
            expires_at = datetime.fromisoformat(payload["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > expires_at:
                return None
            return payload
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    @staticmethod
    async def exchange_code_for_tokens(code: str) -> dict:
        return await YahooOAuthService._request_tokens({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.yahoo_redirect_uri,
        })

    @staticmethod
    async def refresh_access_token(refresh_token: str) -> dict:
        try:
            result = await YahooOAuthService._request_tokens({
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            })
        except Exception as exc:
            record_no_tokens("renew", exc)
            raise
        SIGN_INS.ok(step="renew")
        result["refresh_token"] = result.get("refresh_token") or refresh_token
        return result

    @staticmethod
    async def _request_tokens(data: dict[str, str]) -> dict:
        if not settings.yahoo_client_id or not settings.yahoo_client_secret:
            raise ServiceUnavailableError("YAHOO_NOT_CONFIGURED", "Yahoo OAuth is not configured")

        credentials = f"{settings.yahoo_client_id}:{settings.yahoo_client_secret.get_secret_value()}"
        auth_header = base64.b64encode(credentials.encode()).decode()
        token_data = await provider_post(
            "yahoo",
            YAHOO_TOKEN_URL,
            headers={
                "Authorization": f"Basic {auth_header}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=data,
            expect_key="access_token",
            auth_statuses=(400, 401, 403),
        )
        expires_in = token_data.get("expires_in", 3600)
        return {
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token"),
            "expires_in": expires_in,
            "token_expiry": (datetime.utcnow() + timedelta(seconds=expires_in)).isoformat(),
            # The Yahoo account behind the grant. It keys the connection row so
            # a second Yahoo account is a second row, not an overwrite.
            "guid": token_data.get("xoauth_yahoo_guid") or "",
            # Yahoo echoes the granted scope on some responses and not others;
            # a grant that succeeded is for what was asked.
            "scope": token_data.get("scope") or YAHOO_SCOPE,
        }

    @staticmethod
    def _get_headers(access_token: str) -> dict:
        return {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
