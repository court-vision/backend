"""
What a guest's key reaches, and the mark a guest's request carries.

A guest looks at one public ESPN league without an account (services/accounts/guests.py). Their browser holds a
key and sends it where a signed-in one sends its Clerk session: `Authorization: Bearer cvg_…`. The key
reads and never writes: `GUEST_ROUTES` is the whole of what it reaches, and every other route answers 403
GUEST_NEEDS_ACCOUNT, which the app turns into "make an account".

It is accepted in one place, `api.deps.signed_in_user`. A route guarded by Clerk's own dependencies
(`core.clerk_auth`) takes it for a broken Clerk token, a 401, so nothing is open by omission.

Anybody can become a guest, so theirs are the requests that give way: they are counted for each visitor
(core/rate_limit.py), and they have a few of ESPN's slots, never all of them (services/leagues/providers/http.py).
`asking` is how the code below a route knows.
"""

import re
from contextvars import ContextVar

from cv_core.errors import AuthorizationError
from cv_core.logging import get_logger

log = get_logger("auth")

# Tells it from a Clerk session token (a JWT, `eyJ…`), from cv's (`cvt_…`) and from an API key (`cv_…`).
# Error reports blank it by sight (core/telemetry.py).
TOKEN_PREFIX = "cvg_"

_GET = frozenset({"GET"})
_POST = frozenset({"POST"})

# A lane plan is a search, the one costly ask here
LANE_PLAN = re.compile(r"/v1/internal/teams/\d+/stream-lanes/plan")

# What Home, Week and Team read. The POSTs only work something out: neither ESPN nor a table changes.
GUEST_ROUTES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = (
    (_GET, re.compile(r"/v1/internal/teams/(overview)?")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/league(/(projections|values|streaming-line|trades))?")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/"
                      r"(actions|activity|availability|holds|lineup|pickups|player-lines|protections|stream-lanes)")),
    (_POST, re.compile(r"/v1/internal/teams/\d+/desk(/market)?")),
    (_POST, LANE_PLAN),
    (_GET, re.compile(r"/v1/internal/matchups/(live|past-weeks|upcoming-weeks)/\d+")),
    (_GET, re.compile(r"/v1/internal/streamers/breakout")),
    # "Forget this league": the key itself
    (frozenset({"DELETE"}), re.compile(r"/v1/internal/guest")),
)

_asking: ContextVar[bool] = ContextVar("guest_asking", default=False)


def is_guest_token(token: str) -> bool:
    return token.startswith(TOKEN_PREFIX)


def reaches(method: str, path: str) -> bool:
    """Whether a guest may call this route. `path` is the one the router matched on."""
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in GUEST_ROUTES)


def refuse_other_routes(method: str, path: str) -> None:
    """403 for whatever takes an account."""
    if reaches(method, path):
        return
    log.info("guest_route_refused", method=method, path=path)
    raise AuthorizationError("GUEST_NEEDS_ACCOUNT", "Make an account to do this.")


def mark() -> None:
    """This request is a guest's, for whatever it goes on to call."""
    _asking.set(True)


def asking() -> bool:
    return _asking.get()
