"""
Sentry initialisation and event scrubbing.

`init_sentry(settings)` is called once, before the FastAPI app is created.
Without `SENTRY_DSN` it does nothing (local dev, tests). What gets captured:
unhandled 500s (ASGI integration), `OperationalError` 503s and every
`log.exception(...)` site (via `cv_core.logging.sentry_processor`), plus explicit
`sentry_sdk.capture_exception` calls. INFO+ structlog lines become breadcrumbs.

`scrub_request` is the `before_send` hook: it drops cookies and blanks any key
that looks like a credential anywhere in the event (headers, extra, breadcrumb
data, local variables), and blanks a secret inside a string: behind its name
(`token=...`, a model's repr, a JSON body) or by its looks, with no name near.
The SDK's own `EventScrubber` runs first with an extended denylist; this hook is
the belt to its braces.

`scrub_http_log` does the same to the line httpx logs for every request.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Optional

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

FILTERED = "[Filtered]"

# Substrings that mark a key as sensitive (case-insensitive).
SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "cookie",
    "authorization",
    "api_key",
    "api-key",
    "apikey",
    "espn_s2",
    "swid",
    "email",
    "credential",
    "device_code",   # cv login's long code, which trades for a token
)

# Extra exact-match keys for the SDK's scrubber (it lower-cases and compares whole keys).
EXTRA_DENYLIST = [
    "espn_s2",
    "swid",
    "cookie",
    "email",
    "x-api-key",
    "x_api_key",
    "yahoo_access_token",
    "yahoo_refresh_token",
    "yahoo_token",
    "refresh_token",
    "access_token",
    "device_code",
]

# `espn_s2=...`, `access_token=...` etc. inside URLs / messages.
_QUERY_SECRET_RE = re.compile(
    r"(?i)\b(espn_s2|swid|[a-z_]*token|api[_-]?key|password|secret|client_secret|code)=([^&\s\"'<>]+)"
)

# The same, quoted: a model's repr (`espn_s2='...'`), a JSON body or a dict inside a frame's locals (`"espn_s2": "..."`), also
# escaped once more, and cut off before its closing quote. No bare `code` here: that is how an error names itself.
_QUOTED_SECRET_RE = re.compile(
    r"""(?i)\b(espn_s2|swid|[a-z_]*token|api[_-]?key|password|[a-z_]*secret)"""
    r"""(\\*["']?\s*[:=]\s*\\*["'])(?:\\(?!["'])|[^"'\\])+"""
)

# Any run this long without a space, a dot or a quote is a key and not words: ESPN's `espn_s2` and Yahoo's tokens where
# nothing names them, such as what a DB call was handed.
_LONG_SECRET_RE = re.compile(r"[A-Za-z0-9%+/=_-]{100,}")

# A SWID on its own -- `{GUID}`, raw or percent-encoded -- as ESPN's fan API
# takes it in the URL path, where there is no `swid=` to key on.
_SWID_RE = re.compile(r"(?i)(?:\{|%7B)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:\}|%7D)")

# cv's token and a login's long code (core/cv_tokens.py), the app's key and its sign-in's code (core/app_keys.py),
# and a guest's key (core/guests.py), wherever they stand: a frame's locals are sent as text, with no key in
# front (`args` of a DB call, a request model's repr).
_CV_SECRET_RE = re.compile(r"\bcv[acdgt]_[A-Za-z0-9_-]+")

_MAX_DEPTH = 16


def is_sensitive_key(key: Any) -> bool:
    lowered = str(key).lower()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def scrub_string(value: str) -> str:
    value = _QUOTED_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{FILTERED}", value)
    value = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}={FILTERED}", value)
    value = _CV_SECRET_RE.sub(FILTERED, value)
    value = _LONG_SECRET_RE.sub(FILTERED, value)
    return _SWID_RE.sub(FILTERED, value)


def scrub_value(value: Any, depth: int = 0) -> Any:
    """Recursively blank sensitive keys and redact secrets inside strings."""
    if depth > _MAX_DEPTH:
        return value
    if isinstance(value, dict):
        return {
            k: (FILTERED if is_sensitive_key(k) else scrub_value(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_value(v, depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub_value(v, depth + 1) for v in value)
    if isinstance(value, str):
        return scrub_string(value)
    return value


def scrub_request(event: dict, hint: Optional[dict] = None) -> dict:
    """`before_send`: cookies are dropped outright, everything else is scrubbed in place."""
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("cookies", None)
        env = request.get("env")
        if isinstance(env, dict):
            env.pop("REMOTE_ADDR", None)
    return scrub_value(event)


def _scrub_record(record: logging.LogRecord) -> bool:
    record.msg, record.args = scrub_string(record.getMessage()), ()
    return True


def scrub_http_log() -> None:
    """httpx logs each request's address, and ESPN's fan API takes the whole SWID in its."""
    logging.getLogger("httpx").addFilter(_scrub_record)


def init_sentry(
    settings: Any,
    *,
    process: Optional[str] = None,
    ignore_errors: Iterable[type] = (),
) -> bool:
    """Initialise the SDK when a DSN is configured. Returns True when it did."""
    dsn = settings.sentry_dsn.get_secret_value() if settings.sentry_dsn else ""
    if not dsn:
        return False

    sentry_sdk.init(
        dsn=dsn,
        environment=settings.sentry_environment,
        release=settings.railway_git_commit_sha or None,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
        integrations=[StarletteIntegration(), FastApiIntegration()],
        event_scrubber=EventScrubber(denylist=list(DEFAULT_DENYLIST) + EXTRA_DENYLIST, recursive=True),
        ignore_errors=list(ignore_errors),
        before_send=scrub_request,
        before_send_transaction=scrub_request,  # a slow request's trace names the addresses it asked
    )

    scope = sentry_sdk.get_global_scope()
    scope.set_tag("service", settings.service_name)
    if process:
        scope.set_tag("process", process)
    return True
