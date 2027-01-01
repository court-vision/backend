"""
`core.telemetry.scrub_request` (Sentry `before_send`) never lets cookies,
bearer tokens, API keys, ESPN/Yahoo credentials or emails leave the process.
"""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
import sentry_sdk

from core.telemetry import FILTERED, init_sentry, scrub_http_log, scrub_request, scrub_string


def _event():
    return {
        "event_id": "abc",
        "level": "error",
        "request": {
            "url": "https://api.courtvision.dev/v1/internal/teams/view?team_id=1",
            "method": "GET",
            "cookies": {"espn_s2": "AEB...", "SWID": "{123}"},
            "headers": {
                "Authorization": "Bearer eyJ...",
                "X-API-Key": "cv_abc",
                "Cookie": "espn_s2=AEB",
                "User-Agent": "Mozilla/5.0",
                "X-Correlation-ID": "cid-1",
            },
            "query_string": "team_id=1&espn_s2=AEB123",
            "env": {"REMOTE_ADDR": "203.0.113.9", "SERVER_NAME": "api"},
            "data": {"league_info": {"league_id": 5, "espn_s2": "AEB", "swid": "{1}"}},
        },
        "user": {"id": "42", "email": "jane@example.com"},
        "extra": {
            "yahoo_refresh_token": "r-1",
            "yahoo_access_token": "a-1",
            "team_id": 7,
            "url": "https://fantasysports.yahooapis.com/x?access_token=abc&format=json",
        },
        "breadcrumbs": {"values": [{"category": "log", "data": {"swid": "{1}", "player_id": 3}}]},
        "exception": {
            "values": [
                {
                    "type": "HTTPError",
                    "value": "403 for https://lm-api.espn.com/x?espn_s2=SECRET&swid={S}",
                    "stacktrace": {"frames": [{"vars": {"password": "hunter2", "limit": 20}}]},
                }
            ]
        },
        "tags": {"correlation_id": "cid-1"},
    }


@pytest.mark.unit
@pytest.mark.parametrize("secret", ["cvt_a-terminal_s", "cvd_a-login-s", "cvg_a-guest_s", "cva_the-apps_s", "cvc_its-code-s"])
def test_a_token_of_ours_is_blanked_wherever_it_stands(secret):
    assert scrub_string(f"user_of('{secret}') failed") == f"user_of('{FILTERED}') failed"


@pytest.mark.unit
def test_cookies_are_dropped_and_sensitive_headers_filtered():
    event = scrub_request(_event(), {})
    request = event["request"]
    assert "cookies" not in request
    assert request["headers"]["Authorization"] == FILTERED
    assert request["headers"]["X-API-Key"] == FILTERED
    assert request["headers"]["Cookie"] == FILTERED
    assert request["headers"]["User-Agent"] == "Mozilla/5.0"
    assert request["headers"]["X-Correlation-ID"] == "cid-1"
    assert "REMOTE_ADDR" not in request["env"]


@pytest.mark.unit
def test_credentials_are_filtered_wherever_they_appear():
    event = scrub_request(_event(), {})
    assert event["request"]["data"]["league_info"] == {"league_id": 5, "espn_s2": FILTERED, "swid": FILTERED}
    assert event["user"] == {"id": "42", "email": FILTERED}
    assert event["extra"]["yahoo_refresh_token"] == FILTERED
    assert event["extra"]["yahoo_access_token"] == FILTERED
    assert event["extra"]["team_id"] == 7
    assert event["breadcrumbs"]["values"][0]["data"] == {"swid": FILTERED, "player_id": 3}
    frame_vars = event["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"]
    assert frame_vars == {"password": FILTERED, "limit": 20}
    assert event["tags"]["correlation_id"] == "cid-1"


@pytest.mark.unit
def test_secrets_inside_strings_are_redacted():
    event = scrub_request(_event(), {})
    assert "SECRET" not in event["exception"]["values"][0]["value"]
    assert "{S}" not in event["exception"]["values"][0]["value"]
    assert "403 for https://lm-api.espn.com/x?" in event["exception"]["values"][0]["value"]
    assert event["request"]["query_string"] == f"team_id=1&espn_s2={FILTERED}"
    assert event["extra"]["url"] == f"https://fantasysports.yahooapis.com/x?access_token={FILTERED}&format=json"


@pytest.mark.unit
def test_scrub_string_leaves_ordinary_text_alone():
    assert scrub_string("week=3&team_id=7") == "week=3&team_id=7"
    assert scrub_string("No matchup this week") == "No matchup this week"
    # Correlation ids are UUIDs too; only a braced one is a SWID
    assert scrub_string("cid 3f2a9c1e-1b2c-4d5e-8f90-a1b2c3d4e5f6") == "cid 3f2a9c1e-1b2c-4d5e-8f90-a1b2c3d4e5f6"


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "https://fan.api.espn.com/apis/v2/fans/{3F2A9C1E-1B2C-4D5E-8F90-A1B2C3D4E5F6}",
    "https://fan.api.espn.com/apis/v2/fans/%7B3f2a9c1e-1b2c-4d5e-8f90-a1b2c3d4e5f6%7D",
])
def test_a_bare_swid_is_redacted(url):
    """ESPN's fan API takes the SWID as a path segment, where there is no `swid=` to key on."""
    scrubbed = scrub_string(f"GET {url} failed")
    assert scrubbed == f"GET https://fan.api.espn.com/apis/v2/fans/{FILTERED} failed"


@pytest.mark.unit
def test_cvs_secrets_are_redacted_with_no_key_in_front():
    """A frame's locals go as text: what a DB call was handed, a request model's repr."""
    from core.cv_tokens import DEVICE_PREFIX, TOKEN_PREFIX
    from schemas.cv_sign_in import CvLoginClaimReq

    code, token = f"{DEVICE_PREFIX}Zk-3_x9Q", f"{TOKEN_PREFIX}aB_4-c7D"
    scrubbed = scrub_request({"vars": {"args": [f"'{code}'"], "req": repr(CvLoginClaimReq(device_code=code)),
                                       "call": f"user_of('{token}')", "fn": "cv_sign_in.claim"}})
    assert scrubbed["vars"] == {"args": [f"'{FILTERED}'"], "req": f"CvLoginClaimReq(device_code='{FILTERED}')",
                                "call": f"user_of('{FILTERED}')", "fn": "cv_sign_in.claim"}


ESPN_S2 = "AEB" + "x7Kq%2Fb9Z" * 30
SWID = "{3F2A9C1E-1B2C-4D5E-8F90-A1B2C3D4E5F6}"


def _ways_a_frame_holds_an_espn_sign_in():
    from schemas.common import LeagueInfo
    from schemas.connections import EspnConnectReq

    pair = {"espn_s2": ESPN_S2, "swid": SWID}
    body = json.dumps({"league_info": {"league_id": 5, **pair}})
    return {
        "a model": repr(LeagueInfo(league_id=5, team_name="T", year=2027, **pair)),
        "a request": repr(EspnConnectReq(**pair)),
        "a dict": repr(pair),
        "a body": repr(body.encode()),
        "a body in a string": json.dumps({"body": body}),
        "a body with a letter too many": repr(json.dumps({**pair, "espn_s2": "AEBé" + ESPN_S2[:40]}, ensure_ascii=False).encode()),
        "cut off": repr(pair)[:60],
        "what a call was handed": repr(("connections.store_espn", 11, ESPN_S2, SWID)),
        "a cookie header": f"espn_s2={ESPN_S2}; SWID={SWID}",
    }


@pytest.mark.unit
@pytest.mark.parametrize("way", _ways_a_frame_holds_an_espn_sign_in())
def test_an_espn_sign_in_is_blanked_however_a_frame_holds_it(way):
    scrubbed = scrub_string(_ways_a_frame_holds_an_espn_sign_in()[way])
    assert FILTERED in scrubbed
    assert "x7Kq" not in scrubbed and "3F2A9C1E" not in scrubbed


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "LeagueInfo(league_id=5, team_name='T', error_code='LEAGUE_NOT_FOUND')",
    '{"code": "fantasy", "tokens": 1200}',
    "/app/.venv/lib/python3.12/site-packages/services/leagues/providers/http.py in provider_get",
])
def test_what_helps_to_find_a_fault_stays(text):
    assert scrub_string(text) == text


@pytest.mark.unit
def test_the_line_httpx_logs_for_a_request_has_no_swid(caplog):
    http = logging.getLogger("httpx")
    before = list(http.filters)
    scrub_http_log()
    try:
        with caplog.at_level(logging.INFO, logger="httpx"), httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200))
        ) as client:
            client.get("https://fan.api.espn.com/apis/v2/fans/%7B3F2A9C1E-1B2C-4D5E-8F90-A1B2C3D4E5F6%7D")
    finally:
        http.filters[:] = before
    assert caplog.messages == [f'HTTP Request: GET https://fan.api.espn.com/apis/v2/fans/{FILTERED} "HTTP/1.1 200 OK"']


@pytest.mark.unit
def test_init_sentry_is_a_noop_without_a_dsn():
    settings = SimpleNamespace(
        sentry_dsn=None,
        sentry_environment="development",
        railway_git_commit_sha=None,
        sentry_traces_sample_rate=0.0,
        service_name="court-vision-api",
    )
    assert init_sentry(settings) is False
    assert sentry_sdk.is_initialized() is False
