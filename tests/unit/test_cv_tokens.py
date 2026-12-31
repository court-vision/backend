"""What a cv token reaches (core/cv_tokens.py), and the codes and names of a login."""

import pytest

from core import cv_tokens
from cv_core.errors import AuthorizationError
from services.accounts import cv_sign_in

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/internal/terminal/21/week"),
    ("GET", "/v1/internal/terminal/21/macros/fa"),
    ("POST", "/v1/internal/terminal/21/plans"),
    ("DELETE", "/v1/internal/terminal/21/plans/7"),
    ("GET", "/v1/internal/teams/"),
    ("GET", "/v1/internal/teams/overview"),
    ("POST", "/v1/internal/ai/conversations"),
    ("POST", "/v1/internal/ai/conversations/12/turns"),
    ("GET", "/v1/internal/cv/me"),
    ("DELETE", "/v1/internal/cv/me"),
])
def test_what_the_terminal_uses_is_open(method, path):
    cv_tokens.refuse_other_routes(method, path)


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/internal/teams/add"),
    ("DELETE", "/v1/internal/teams/remove"),
    ("GET", "/v1/internal/teams/21/league"),
    ("POST", "/v1/internal/teams/"),
    ("GET", "/v1/internal/ai/conversations"),
    ("PUT", "/v1/internal/ai/settings"),
    ("DELETE", "/v1/internal/ai/conversations/12"),
    ("POST", "/v1/internal/ai/conversations/12/turns/x"),
    # Another terminal, or the list of them, is the person's on Court Vision
    ("GET", "/v1/internal/cv/logins/WDJB-MJHT"),
    ("POST", "/v1/internal/cv/logins/WDJB-MJHT/approve"),
    ("GET", "/v1/internal/cv/terminals"),
    ("DELETE", "/v1/internal/cv/terminals/3"),
    ("POST", "/v1/internal/api-keys/"),
    ("GET", "/v1/internal/connections/"),
    ("GET", "/v1/internal/terminal/"),
    ("GET", "/v1/internal/terminals"),
    ("GET", "/x/v1/internal/terminal/21/week"),
    ("GET", "/v1/internal/terminal/21/week\n"),   # `.` stops at a line's end, and nothing follows it
])
def test_everything_else_is_refused(method, path):
    with pytest.raises(AuthorizationError) as refused:
        cv_tokens.refuse_other_routes(method, path)
    assert refused.value.error_code == "CV_TOKEN_NOT_ALLOWED"


@pytest.mark.parametrize("token,ours", [("cvt_abc", True), ("cv_abc", False), ("eyJhbGciOi", False), ("", False)])
def test_our_token_is_told_from_the_others(token, ours):
    assert cv_tokens.is_cv_token(token) is ours


def test_a_code_reads_the_same_however_it_is_typed():
    for typed in ("WDJB-MJHT", "wdjb-mjht", "wdjbmjht", " WDJB MJHT "):
        assert cv_sign_in.clean_code(typed) == "WDJB-MJHT"
    # Not a code, so it finds nothing (and fits the column it is compared with)
    assert len(cv_sign_in.clean_code("W" * 20)) <= 9


def test_a_new_code_has_no_letters_to_mix_up():
    code = cv_sign_in._new_code()
    assert len(code) == 9 and code[4] == "-"
    assert set(code) - {"-"} <= set(cv_sign_in.CODE_LETTERS)
    assert not set("AEIOU01") & set(cv_sign_in.CODE_LETTERS)


@pytest.mark.parametrize("name,shown", [
    ("james-mbp.local (macOS)", "james-mbp.local (macOS)"),
    ("two\nlines\x1b[31m", "two lines [31m"),
    ("right\u202eto left", "right to left"),   # a mark that would print the rest backwards
    ("   ", "A terminal"),
    ("x" * 90, "x" * 60),
])
def test_a_terminals_name_is_one_plain_line(name, shown):
    assert cv_sign_in.clean_name(name) == shown
