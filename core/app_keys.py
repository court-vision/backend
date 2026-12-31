"""
What the iPhone app's key is, and what it reaches.

The app never holds a Clerk session. Signing in (services/accounts/app_sign_in.py) gets it a key of its own, which it
keeps in the phone's Keychain and sends where a browser sends its session: `Authorization: Bearer cva_…`.
The key lives for months, so it reaches only what the app's screens use: `APP_ROUTES` is the whole of it, and
every other route answers 403. A stolen key can't make API keys, connect or read a fantasy account, or let
another device in.

It is accepted in one place, `api.deps.signed_in_user`. A route guarded by Clerk's own dependencies
(`core.clerk_auth`) takes it for a broken Clerk token, a 401, so nothing is open by omission.

A new screen's routes get a line here. Never take one away while a version of the app that calls it is in use: an
app on a phone is not the newest until its person updates it.
"""

import re

from cv_core.errors import AuthorizationError
from cv_core.logging import get_logger

log = get_logger("auth")

# Tells it from a Clerk session token (a JWT, `eyJ…`), cv's (`cvt_…`), a guest's (`cvg_…`) and an API key (`cv_…`).
TOKEN_PREFIX = "cva_"
# What the page hands the app, which trades for a key. Error reports blank both by sight (core/telemetry.py).
CODE_PREFIX = "cvc_"

_GET = frozenset({"GET"})
_POST = frozenset({"POST"})

APP_ROUTES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = (
    # Home: every team, the picked one's log and its matchup tonight, and Dime's last check-ins
    (_GET, re.compile(r"/v1/internal/teams/(overview)?")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/activity")),
    (_GET, re.compile(r"/v1/internal/matchups/live/\d+")),
    (_GET, re.compile(r"/v1/internal/ai/(usage|checkins)")),
    # Week: the desk and its market, which are POSTs for what they are asked with and send nothing, the averages of
    # its free agents, what is set to run on the team, and the other weeks
    (_POST, re.compile(r"/v1/internal/teams/\d+/desk(/market)?")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/(player-lines|pickups|stream-lanes|protections|holds)")),
    (_GET, re.compile(r"/v1/internal/matchups/(past|upcoming)-weeks/\d+")),
    (_GET, re.compile(r"/v1/internal/streamers/breakout")),
    # Whose key it is, and signing out: this key itself
    (frozenset({"GET", "DELETE"}), re.compile(r"/v1/internal/app/me")),
)


def is_app_key(token: str) -> bool:
    return token.startswith(TOKEN_PREFIX)


def reaches(method: str, path: str) -> bool:
    """Whether the app may call this route. `path` is the one the router matched on."""
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in APP_ROUTES)


def refuse_other_routes(method: str, path: str) -> None:
    """403 for a route the app has no screen for."""
    if reaches(method, path):
        return
    log.warning("app_key_route_refused", method=method, path=path)
    raise AuthorizationError("APP_KEY_NOT_ALLOWED", "The app can't do this. Do it on courtvision.dev.")
