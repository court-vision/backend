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
from typing import Optional
from urllib.parse import urlencode

from cv_core.errors import ServiceUnavailableError
from core.settings import settings
from services.providers.http import provider_post

YAHOO_AUTH_URL = "https://api.login.yahoo.com/oauth2/request_auth"
YAHOO_TOKEN_URL = "https://api.login.yahoo.com/oauth2/get_token"
YAHOO_API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"

# What the app asks Yahoo for. Yahoo grants exactly the permission the app was
# approved for in its developer console: Court Vision holds Read (2026-09-15),
# and asking for the read/write scope (`fspt-w`) from a read-only app fails at
# the authorize step, so this changes only when that approval does. The scope
# a connection was granted is stored on its row so the write gate can read it.
YAHOO_SCOPE = "fspt-r"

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
        result = await YahooOAuthService._request_tokens({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        })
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
