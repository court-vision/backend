"""
What a cv token is, and what it reaches.

cv is the terminal as a program of its own. `cv login` gets it a token (services/accounts/cv_sign_in.py),
which it sends where a browser sends its Clerk session: `Authorization: Bearer cvt_…`. The token
lives in a file on someone's computer for months, so it reaches only what the terminal uses:
`CV_ROUTES` is the whole of it, and every other route answers 403. A leaked token can't change
account settings, make API keys or approve another terminal.

It is accepted in one place, `api.deps.get_db_user`. A route guarded by Clerk's own dependencies
(`core.clerk_auth`) takes it for a broken Clerk token, a 401, so nothing is open by omission.

A new route the terminal needs goes under /v1/internal/terminal/, and then needs no line here.
"""

import re

from cv_core.errors import AuthorizationError
from cv_core.logging import get_logger

log = get_logger("auth")

# Tells our token from a Clerk session token (a JWT, `eyJ…`) and from an API key (`cv_…`).
TOKEN_PREFIX = "cvt_"
# A login's long code, which trades for a token. Named too, so error reports can blank both by
# sight (core/telemetry.py).
DEVICE_PREFIX = "cvd_"

_ANY = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

CV_ROUTES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = (
    # The terminal's own routes: the week, macros, plans and what it sends, the everyday commands
    (_ANY, re.compile(r"/v1/internal/terminal/.+")),
    # The folders under /week, and where each team stands (`ls`)
    (frozenset({"GET"}), re.compile(r"/v1/internal/teams/(overview)?")),
    # `dime`: a conversation, and its turns
    (frozenset({"POST"}), re.compile(r"/v1/internal/ai/conversations(/\d+/turns)?")),
    # `cv whoami` and `cv logout`: this token itself
    (frozenset({"GET", "DELETE"}), re.compile(r"/v1/internal/cv/me")),
)


def is_cv_token(token: str) -> bool:
    return token.startswith(TOKEN_PREFIX)


def reaches(method: str, path: str) -> bool:
    """Whether a cv token may call this route. `path` is the one the router matched on."""
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in CV_ROUTES)


def refuse_other_routes(method: str, path: str) -> None:
    """403 for a route the terminal has no use for."""
    if reaches(method, path):
        return
    log.warning("cv_token_route_refused", method=method, path=path)
    raise AuthorizationError("CV_TOKEN_NOT_ALLOWED", "cv can't do this. Do it on Court Vision.")
