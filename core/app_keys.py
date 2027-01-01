"""
What the iPhone app's key is, and what it reaches.

The app never holds a Clerk session. Signing in (services/accounts/app_sign_in.py) gets it a key of its own, which it
keeps in the phone's Keychain and sends where a browser sends its session: `Authorization: Bearer cva_…`.
The key lives for months, so it reaches only what the app's screens use, and every other route answers 403. A
stolen key can't make API keys, read what a person signs in to ESPN with, take an ESPN account or a team away, or let
another device in. One that may move can hand in an ESPN sign-in, by connecting it or along with a team. ESPN is asked
about it before it is kept, one that it refuses isn't, and no answer ever carries it. It can also add
a team, from a public league or from an ESPN or Yahoo account its person has connected.

- Every key reads: `APP_ROUTES`.
- A key may move, on a team or in a draft room, only when its sign-in came back to the app through the address that
  iOS gives to our app alone (services/accounts/app_sign_in.py): `MOVE_ROUTES`. Any app can claim the other way back, the
  scheme, so a key handed out that way only reads, for good, and so does every key from before there were two ways. The
  settings count as moves: what a team is set to is what Court Vision or Dime then sends to ESPN for it. So does
  connecting ESPN, and looking through an account that is connected.

It is accepted in one place, `api.deps.signed_in_user`. A route guarded by Clerk's own dependencies
(`core.clerk_auth`) takes it for a broken Clerk token, a 401, so nothing is open by omission.

A new screen's routes get a line here, and one that changes a team, a draft or a setting, or has Dime work, gets it in
`MOVE_ROUTES`. Never take one away while a version of the app that calls it is in use: an app on a phone is not the newest until
its person updates it.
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
_PUT = frozenset({"PUT"})
_PATCH = frozenset({"PATCH"})
_DELETE = frozenset({"DELETE"})

Routes = tuple[tuple[frozenset[str], re.Pattern[str]], ...]

APP_ROUTES: Routes = (
    # Home: every team, the picked one's log and its matchup tonight, and Dime's last check-ins
    (_GET, re.compile(r"/v1/internal/teams/(overview)?")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/activity")),
    (_GET, re.compile(r"/v1/internal/matchups/live/\d+")),
    (_GET, re.compile(r"/v1/internal/ai/(usage|checkins)")),
    # Week: the desk and its market, which are POSTs for what they are asked with and send nothing, the averages of
    # its free agents, a day's lineup, what is set to run on the team, and the other weeks
    (_POST, re.compile(r"/v1/internal/teams/\d+/desk(/market)?")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/(player-lines|lineup|pickups|stream-lanes|protections|holds)")),
    (_GET, re.compile(r"/v1/internal/matchups/(past|upcoming)-weeks/\d+")),
    (_GET, re.compile(r"/v1/internal/streamers/breakout")),
    # Team: every roster in the league projected and priced over the season, the trades both sides gain from, and what
    # one would do to both, which is a POST for the players it is asked about. Nothing here sends a trade
    (_GET, re.compile(r"/v1/internal/teams/\d+/league/(projections|values|trades)")),
    (_POST, re.compile(r"/v1/internal/teams/\d+/league/moves/test")),
    # Draft: every room, one with its picks, its board, how a finished one went, and who has the seat, Dime or the person
    (_GET, re.compile(r"/v1/internal/drafts")),
    (_GET, re.compile(r"/v1/internal/drafts/\d+(/(board|recap|dime))?")),
    # A new room is set up from its league's own settings: the order the teams pick in, and the rounds
    (_GET, re.compile(r"/v1/internal/teams/\d+/league")),
    # Account: what runs by itself on each team, how its person hears of it and on which devices, which ESPN sign-ins
    # still work, and what else is signed in
    (_GET, re.compile(r"/v1/internal/notifications/(preferences|team-preferences|push)")),
    (_GET, re.compile(r"/v1/internal/connections/")),
    (_GET, re.compile(r"/v1/internal/(app/phones|cv/terminals)")),
    # Dime: the past chats and one of them, a day of its check-ins, what it is asked to do later, what it keeps in mind and
    # how its moves went. A move that it offers is read again right before it goes out
    (_GET, re.compile(r"/v1/internal/ai/(conversations(/\d+)?|timeline|asks|notes|proposals/\d+)")),
    (_GET, re.compile(r"/v1/internal/teams/\d+/move-outcomes")),
    # Whose key it is, and signing out: this key itself
    (frozenset({"GET", "DELETE"}), re.compile(r"/v1/internal/app/me")),
)

# What the Week desk does to a team, what a person does in a draft room or has Dime do, and what the Account desk sets
MOVE_ROUTES: Routes = (
    # Now, on ESPN: a day's lineup or several days', and an add or a drop
    (_POST, re.compile(r"/v1/internal/teams/\d+/(lineup/moves|lineups)")),
    (_POST, re.compile(r"/v1/internal/teams/\d+/roster/transactions")),
    # Later, by itself: a pickup, and a spot that streams. What a lane would do is asked right before one is started
    (_POST, re.compile(r"/v1/internal/teams/\d+/pickups")),
    (_DELETE, re.compile(r"/v1/internal/teams/\d+/pickups/\d+")),
    (_POST, re.compile(r"/v1/internal/teams/\d+/stream-lanes(/plan)?")),
    (frozenset({"PATCH", "DELETE"}), re.compile(r"/v1/internal/teams/\d+/stream-lanes/\d+")),
    # What holds those back: who is never dropped, and a hold of Dime's, which a person only clears
    (frozenset({"PUT", "DELETE"}), re.compile(r"/v1/internal/teams/\d+/protections/\d+")),
    (_DELETE, re.compile(r"/v1/internal/teams/\d+/holds/\d+")),
    # Draft: a new room, a finished ESPN draft brought into one, the person's seat in it, a pick and taking one back, the
    # other seats' picks in a mock, and handing Dime the seat. None of them says anything to ESPN: in a live draft the pick
    # goes there from the person's own browser
    (_POST, re.compile(r"/v1/internal/drafts")),
    (_PATCH, re.compile(r"/v1/internal/drafts/\d+")),
    (_POST, re.compile(r"/v1/internal/drafts/\d+/(import|picks|mock/advance|dime/seat)")),
    (_DELETE, re.compile(r"/v1/internal/drafts/\d+/picks/\d+")),
    # The room that was opened for a finished ESPN draft goes again when ESPN has none to bring in
    (_DELETE, re.compile(r"/v1/internal/drafts/\d+")),
    # What runs by itself, how its person hears of it, and Dime's memory and place in draft rooms
    (_PUT, re.compile(r"/v1/internal/notifications/(preferences|team-preferences/\d+)")),
    (_PUT, re.compile(r"/v1/internal/ai/(settings|autopilot/\d+)")),
    # Adding a team: an ESPN account its person signed in to on ESPN's own page, the teams on it, and the ones they want
    (_POST, re.compile(r"/v1/internal/connections/espn")),
    (_GET, re.compile(r"/v1/internal/connections/\d+/espn/teams")),
    (_POST, re.compile(r"/v1/internal/teams/add")),
    # Signing another phone or a terminal out
    (_DELETE, re.compile(r"/v1/internal/(app/phones|cv/terminals)/\d+")),
    # Dime: a message to it, and a look at a team now. Either is paid for, and may end in a move on a team that is at AI
    (_POST, re.compile(r"/v1/internal/ai/(conversations(/\d+/turns)?|checkins)")),
    # The one move that Dime may send for its person when an ask's time comes
    (_PUT, re.compile(r"/v1/internal/ai/asks/\d+/approval")),
    # What was asked for later, what it keeps in mind, and a chat
    (_DELETE, re.compile(r"/v1/internal/ai/(asks|notes|conversations)/\d+")),
    (_POST, re.compile(r"/v1/internal/ai/notes")),
    (_PATCH, re.compile(r"/v1/internal/ai/notes/\d+")),
    # A change that it offers: let go, or a hold of its set on the team (the service takes one only from an offer)
    (_POST, re.compile(r"/v1/internal/ai/proposals/\d+/dismiss")),
    (_POST, re.compile(r"/v1/internal/teams/\d+/holds")),
)


def is_app_key(token: str) -> bool:
    return token.startswith(TOKEN_PREFIX)


def _named(routes: Routes, method: str, path: str) -> bool:
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in routes)


def reaches(method: str, path: str, may_move: bool) -> bool:
    """Whether the app may call this route with such a key. `path` is the one the router matched on."""
    return _named(APP_ROUTES, method, path) or (may_move and _named(MOVE_ROUTES, method, path))


def refuse_other_routes(method: str, path: str, may_move: bool) -> None:
    """403 for a route the app has no screen for, and for a move with a key that only reads. That one is said apart:
    signing in again gets the phone a key that moves."""
    if reaches(method, path, may_move):
        return
    log.warning("app_key_route_refused", method=method, path=path, may_move=may_move)
    if _named(MOVE_ROUTES, method, path):
        raise AuthorizationError("APP_KEY_READ_ONLY", "Sign in again on this phone to make moves and change settings.")
    raise AuthorizationError("APP_KEY_NOT_ALLOWED", "The app can't do this. Do it on courtvision.dev.")
