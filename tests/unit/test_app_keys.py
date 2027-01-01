"""What the iPhone app's key reaches (core/app_keys.py), and the secret its sign-in is tied to."""

import pytest

from core import app_keys, cv_tokens, guests
from cv_core.errors import AuthorizationError
from services.accounts import app_sign_in

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/internal/teams/"),
    ("GET", "/v1/internal/teams/overview"),
    ("GET", "/v1/internal/teams/21/activity"),
    ("GET", "/v1/internal/matchups/live/21"),
    ("GET", "/v1/internal/ai/usage"),
    ("GET", "/v1/internal/ai/checkins"),
    ("GET", "/v1/internal/teams/21/lineup"),
    ("GET", "/v1/internal/teams/21/league/projections"),
    ("GET", "/v1/internal/teams/21/league/values"),
    ("GET", "/v1/internal/teams/21/league/trades"),
    # What a trade would do is asked with its players, and nothing is sent
    ("POST", "/v1/internal/teams/21/league/moves/test"),
    ("GET", "/v1/internal/drafts"),
    ("GET", "/v1/internal/drafts/7"),
    ("GET", "/v1/internal/drafts/7/board"),
    ("GET", "/v1/internal/drafts/7/recap"),
    ("GET", "/v1/internal/drafts/7/dime"),
    ("GET", "/v1/internal/teams/21/league"),
    ("GET", "/v1/internal/notifications/preferences"),
    ("GET", "/v1/internal/notifications/team-preferences"),
    ("GET", "/v1/internal/notifications/push"),
    ("GET", "/v1/internal/connections/"),
    ("GET", "/v1/internal/app/phones"),
    ("GET", "/v1/internal/cv/terminals"),
    ("GET", "/v1/internal/ai/conversations"),
    ("GET", "/v1/internal/ai/conversations/7"),
    ("GET", "/v1/internal/ai/timeline"),
    ("GET", "/v1/internal/ai/asks"),
    ("GET", "/v1/internal/ai/notes"),
    ("GET", "/v1/internal/ai/proposals/7"),
    ("GET", "/v1/internal/teams/21/move-outcomes"),
    ("GET", "/v1/internal/app/me"),
    ("DELETE", "/v1/internal/app/me"),
])
@pytest.mark.parametrize("may_move", [False, True])
def test_what_the_app_reads_is_open_to_every_key(method, path, may_move):
    app_keys.refuse_other_routes(method, path, may_move)


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/internal/teams/21/lineup/moves"),
    ("POST", "/v1/internal/teams/21/lineups"),
    ("POST", "/v1/internal/teams/21/roster/transactions"),
    ("POST", "/v1/internal/teams/21/pickups"),
    ("DELETE", "/v1/internal/teams/21/pickups/3"),
    ("POST", "/v1/internal/teams/21/stream-lanes/plan"),
    ("POST", "/v1/internal/teams/21/stream-lanes"),
    ("PATCH", "/v1/internal/teams/21/stream-lanes/3"),
    ("DELETE", "/v1/internal/teams/21/stream-lanes/3"),
    ("PUT", "/v1/internal/teams/21/protections/5104157"),
    ("DELETE", "/v1/internal/teams/21/protections/5104157"),
    ("DELETE", "/v1/internal/teams/21/holds/3"),
    # Dime's answer is paid for, and may be a move of its own on a team that is at AI
    ("POST", "/v1/internal/ai/conversations"),
    ("POST", "/v1/internal/ai/conversations/7/turns"),
    ("DELETE", "/v1/internal/ai/conversations/7"),
    ("POST", "/v1/internal/ai/checkins"),
    ("DELETE", "/v1/internal/ai/asks/7"),
    ("PUT", "/v1/internal/ai/asks/7/approval"),
    ("POST", "/v1/internal/ai/notes"),
    ("PATCH", "/v1/internal/ai/notes/7"),
    ("DELETE", "/v1/internal/ai/notes/7"),
    ("POST", "/v1/internal/ai/proposals/7/dismiss"),
    ("POST", "/v1/internal/teams/21/holds"),
    ("POST", "/v1/internal/drafts"),
    ("PATCH", "/v1/internal/drafts/7"),
    ("DELETE", "/v1/internal/drafts/7"),
    ("POST", "/v1/internal/drafts/7/import"),
    ("POST", "/v1/internal/drafts/7/picks"),
    ("DELETE", "/v1/internal/drafts/7/picks/22"),
    ("POST", "/v1/internal/drafts/7/mock/advance"),
    ("POST", "/v1/internal/drafts/7/dime/seat"),
    # What a team is set to is what gets sent for it later
    ("PUT", "/v1/internal/notifications/preferences"),
    ("PUT", "/v1/internal/notifications/team-preferences/21"),
    ("PUT", "/v1/internal/ai/autopilot/21"),
    ("PUT", "/v1/internal/ai/settings"),
    ("DELETE", "/v1/internal/app/phones/3"),
    ("DELETE", "/v1/internal/cv/terminals/3"),
    ("POST", "/v1/internal/connections/espn"),
    ("GET", "/v1/internal/connections/3/espn/teams"),
    ("POST", "/v1/internal/teams/add"),
])
def test_a_move_takes_a_key_that_may_move(method, path):
    app_keys.refuse_other_routes(method, path, True)
    with pytest.raises(AuthorizationError) as refused:
        app_keys.refuse_other_routes(method, path, False)
    assert refused.value.error_code == "APP_KEY_READ_ONLY"


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/internal/teams/"),
    ("DELETE", "/v1/internal/teams/remove"),
    ("PUT", "/v1/internal/teams/update"),
    ("GET", "/v1/internal/teams/21"),
    # What an answer or a call of Dime's was worth is said on the AI desk
    ("POST", "/v1/internal/ai/turns/7/feedback"),
    ("PUT", "/v1/internal/ai/decisions/7/verdict"),
    ("GET", "/v1/internal/teams/21/lineup/plan"),
    ("POST", "/v1/internal/teams/21/league/sync"),
    ("POST", "/v1/internal/teams/21/lineup/moves\n"),
    # What the page that is in ESPN's draft room tells of it is the website's
    ("POST", "/v1/internal/drafts/7/sync/init"),
    ("POST", "/v1/internal/drafts/7/dime/notes"),
    ("POST", "/v1/internal/drafts/7/dime/chat"),
    # Handing a team back to the account's settings, and a browser's push, are Court Vision's
    ("DELETE", "/v1/internal/notifications/team-preferences/21"),
    ("POST", "/v1/internal/notifications/push/devices"),
    ("POST", "/v1/internal/notifications/push/devices/remove"),
    ("POST", "/v1/internal/notifications/push/test"),
    # It lists what is signed in and can end it, and never lets another in
    ("POST", "/v1/internal/app/sign-ins"),
    ("POST", "/v1/internal/cv/logins/WDJB-MJHT/approve"),
    ("GET", "/v1/internal/cv/me"),
    ("POST", "/v1/internal/api-keys/"),
    # It connects an ESPN account and adds its teams, and never takes one away or signs in to Yahoo
    ("GET", "/v1/internal/connections/espn"),
    ("POST", "/v1/internal/connections/3/verify"),
    ("DELETE", "/v1/internal/connections/3"),
    ("GET", "/v1/internal/yahoo/authorize"),
    ("GET", "/x/v1/internal/teams/"),
    ("GET", "/v1/internal/teams/\n"),
])
@pytest.mark.parametrize("may_move", [False, True])
def test_everything_else_is_refused_whatever_the_key(method, path, may_move):
    with pytest.raises(AuthorizationError) as refused:
        app_keys.refuse_other_routes(method, path, may_move)
    assert refused.value.error_code == "APP_KEY_NOT_ALLOWED"


@pytest.mark.parametrize("token,whose", [
    ("cva_abc", "app"), ("cvt_abc", "terminal"), ("cvg_abc", "guest"), ("cvc_abc", None), ("cv_abc", None), ("eyJhbGciOi", None),
])
def test_each_key_is_told_from_the_others(token, whose):
    told = {"app": app_keys.is_app_key(token), "terminal": cv_tokens.is_cv_token(token), "guest": guests.is_guest_token(token)}
    assert [name for name, ours in told.items() if ours] == ([whose] if whose else [])


def test_the_challenge_is_the_standards():
    """The example in RFC 7636, appendix B."""
    assert app_sign_in.challenge_of("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
