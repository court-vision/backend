"""What a guest's key reaches (core/guests.py)."""

import contextvars

import pytest

from core import guests
from cv_core.errors import AuthorizationError

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/internal/teams/"),
    ("GET", "/v1/internal/teams/overview"),
    ("GET", "/v1/internal/teams/21/league"),
    ("GET", "/v1/internal/teams/21/league/values"),
    ("GET", "/v1/internal/teams/21/actions"),
    ("GET", "/v1/internal/teams/21/stream-lanes"),
    ("POST", "/v1/internal/teams/21/stream-lanes/plan"),
    ("POST", "/v1/internal/teams/21/desk"),
    ("POST", "/v1/internal/teams/21/desk/market"),
    ("GET", "/v1/internal/matchups/live/21"),
    ("GET", "/v1/internal/streamers/breakout"),
    ("DELETE", "/v1/internal/guest"),
])
def test_what_home_week_and_team_read_is_open(method, path):
    guests.refuse_other_routes(method, path)


@pytest.mark.parametrize("method,path", [
    # The writes that sit beside a read, at the same address or under it
    ("POST", "/v1/internal/teams/21/stream-lanes"),
    ("POST", "/v1/internal/teams/21/holds"),
    ("POST", "/v1/internal/teams/21/pickups"),
    ("PUT", "/v1/internal/teams/21/protections/7"),
    ("POST", "/v1/internal/teams/21/lineup/moves"),
    ("POST", "/v1/internal/teams/21/lineups"),
    ("POST", "/v1/internal/teams/21/roster/transactions"),
    ("POST", "/v1/internal/teams/21/league/sync"),
    ("POST", "/v1/internal/teams/add"),
    ("DELETE", "/v1/internal/teams/remove"),
    ("GET", "/v1/internal/ai/conversations"),
    ("POST", "/v1/internal/ai/conversations"),
    ("GET", "/v1/internal/connections/"),
    ("POST", "/v1/internal/api-keys/"),
    ("GET", "/v1/internal/terminal/21/week"),
    ("GET", "/v1/internal/teams/21/desk"),
    ("GET", "/x/v1/internal/teams/21/league"),
    ("GET", "/v1/internal/teams/21/league\n"),
    ("GET", "/v1/internal/teams/21/league/values/x"),
])
def test_everything_else_takes_an_account(method, path):
    with pytest.raises(AuthorizationError) as refused:
        guests.refuse_other_routes(method, path)
    assert (refused.value.status_code, refused.value.error_code) == (403, "GUEST_NEEDS_ACCOUNT")


@pytest.mark.parametrize("token,theirs", [("cvg_abc", True), ("cvt_abc", False), ("cv_abc", False), ("eyJhbGciOi", False)])
def test_a_guests_key_is_told_from_the_others(token, theirs):
    assert guests.is_guest_token(token) is theirs


def test_the_mark_stays_with_the_request_that_made_it():
    def a_request():
        guests.mark()
        return guests.asking()

    assert contextvars.copy_context().run(a_request) is True
    assert guests.asking() is False
