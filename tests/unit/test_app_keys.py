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
    ("GET", "/v1/internal/app/me"),
    ("DELETE", "/v1/internal/app/me"),
])
def test_what_the_app_uses_is_open(method, path):
    app_keys.refuse_other_routes(method, path)


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/internal/teams/"),
    ("POST", "/v1/internal/teams/add"),
    ("DELETE", "/v1/internal/teams/remove"),
    ("GET", "/v1/internal/teams/21"),
    ("PUT", "/v1/internal/ai/settings"),
    # Another phone, or the list of them, is the person's on Court Vision
    ("POST", "/v1/internal/app/sign-ins"),
    ("GET", "/v1/internal/app/phones"),
    ("DELETE", "/v1/internal/app/phones/3"),
    ("POST", "/v1/internal/cv/logins/WDJB-MJHT/approve"),
    ("GET", "/v1/internal/cv/me"),
    ("POST", "/v1/internal/api-keys/"),
    ("GET", "/v1/internal/connections/"),
    ("GET", "/x/v1/internal/teams/"),
    ("GET", "/v1/internal/teams/\n"),
])
def test_everything_else_is_refused(method, path):
    with pytest.raises(AuthorizationError) as refused:
        app_keys.refuse_other_routes(method, path)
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
