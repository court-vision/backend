"""
Exception handlers and CORS.

`render_error(request, exc)` is the one place an exception becomes an HTTP
response. It classifies:

- `AppError` (cv_core.errors)             -> its status / api_status / error_code
- `HTTPException` (residual FastAPI)   -> as raised, `error_code = HTTP_{code}`
- `RequestValidationError`             -> 422 VALIDATION_ERROR, `data.errors`
- peewee `OperationalError`/`InterfaceError` -> 503 DATABASE_UNAVAILABLE
- anything else                        -> 500 INTERNAL_ERROR, logged with the
  stack trace; the body never contains exception text

Every error body is the standard envelope with `data.correlation_id`, and every
error response carries `X-Correlation-ID` and `X-Error-Code` headers (the CORS
config exposes both to browsers).

Peewee connections are opened and released inside `db.base.run_db` workers;
the event-loop-side error handler only renders the stable response contract.
"""

from __future__ import annotations

import os
import re

import uuid
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from peewee import InterfaceError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

from cv_core.errors import (
    DATABASE_UNAVAILABLE_CODE,
    INTERNAL_ERROR_CODE,
    VALIDATION_ERROR_CODE,
    AppError,
    api_status_for,
)
from cv_core.correlation_middleware import CORRELATION_HEADER, ERROR_CODE_HEADER
from cv_core.logging import get_correlation_id, get_logger
from schemas.common import ApiStatus, error_response

DB_ERRORS = (OperationalError, InterfaceError)

_LOG_METHODS = {"debug", "info", "warning", "error", "critical"}


def correlation_id_for(request: Request) -> str:
    """The request's correlation id from state, context, header — or a new one."""
    state = request.scope.get("state") or {}
    cid = state.get("correlation_id") or get_correlation_id() or request.headers.get(CORRELATION_HEADER)
    return cid or str(uuid.uuid4())


def error_json_response(
    request: Request,
    *,
    status_code: int,
    api_status: ApiStatus,
    error_code: str,
    message: str,
    data: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
) -> JSONResponse:
    """The standard error envelope plus the correlation / error-code headers."""
    cid = correlation_id_for(request)
    payload = dict(data or {})
    payload["correlation_id"] = cid
    response_headers = dict(headers or {})
    response_headers[CORRELATION_HEADER] = cid
    response_headers[ERROR_CODE_HEADER] = error_code
    return JSONResponse(
        status_code=status_code,
        content=error_response(
            message=message,
            status=api_status,
            error_code=error_code,
            data=jsonable_encoder(payload),
        ),
        headers=response_headers,
    )


def render_error(request: Request, exc: BaseException) -> JSONResponse:
    log = get_logger("http")
    path = request.url.path

    if isinstance(exc, AppError):
        level = exc.log_level if exc.log_level in _LOG_METHODS else "error"
        getattr(log, level)(
            "app_error",
            error_code=exc.error_code,
            status_code=exc.status_code,
            path=path,
            message=exc.message,
            exc_info=exc if exc.status_code >= 500 else None,
        )
        return error_json_response(
            request,
            status_code=exc.status_code,
            api_status=exc.api_status,
            error_code=exc.error_code,
            message=exc.message,
            data=exc.data,
        )

    if isinstance(exc, RequestValidationError):
        # Without `input`, what was sent: it can be an ESPN sign-in with half of it missing
        errors = jsonable_encoder([{k: v for k, v in e.items() if k != "input"} for e in exc.errors()])
        log.info("validation_error", path=path, errors=errors)
        return error_json_response(
            request,
            status_code=422,
            api_status=ApiStatus.VALIDATION_ERROR,
            error_code=VALIDATION_ERROR_CODE,
            message="Request validation failed",
            data={"errors": errors},
        )

    if isinstance(exc, DB_ERRORS):
        log.exception("database_unavailable", path=path, error=type(exc).__name__)
        return error_json_response(
            request,
            status_code=503,
            api_status=ApiStatus.SERVER_ERROR,
            error_code=DATABASE_UNAVAILABLE_CODE,
            message="Database temporarily unavailable",
        )

    if isinstance(exc, StarletteHTTPException):
        status_code = exc.status_code
        detail = exc.detail
        if isinstance(detail, str) and detail:
            message, data = detail, None
        else:
            message, data = f"HTTP {status_code}", ({"detail": detail} if detail is not None else None)
        log_method = log.warning if status_code >= 500 else log.info
        log_method("http_exception", status_code=status_code, path=path, message=message)
        return error_json_response(
            request,
            status_code=status_code,
            api_status=api_status_for(status_code),
            error_code=f"HTTP_{status_code}",
            message=message,
            data=data,
            headers=exc.headers,
        )

    log.exception("unhandled_error", path=path, error=type(exc).__name__)
    return error_json_response(
        request,
        status_code=500,
        api_status=ApiStatus.SERVER_ERROR,
        error_code=INTERNAL_ERROR_CODE,
        message="Something went wrong on our side",
    )


async def handle_error(request: Request, exc: Exception) -> JSONResponse:
    return render_error(request, exc)


ALLOWED_ORIGINS = [
    "http://localhost:3000",  # Frontend
    "http://localhost:8080",  # Features server
    "https://www.courtvisionaries.live",  # Production
    "https://courtvisionaries.live",  # Production
    "https://www.courtvision.dev",  # Production
    "https://courtvision.dev",  # Production
    "https://sqlmate.courtvision.dev",  # SQLMate
]

# Vercel preview deployments of the `courtvision` project. Every preview gets a
# hostname of its own -- `courtvision-git-<branch>-...` for a branch alias and
# `courtvision-<hash>-...` for a single deployment -- so no static list can
# cover them, and without this the browser refuses every call a preview makes
# to this API. Starlette matches with `fullmatch`; the anchors are here anyway
# so the intent survives a reader who does not know that.
#
# Narrow on purpose. `allow_credentials=True` means an allowed origin can make
# authenticated requests, so this must never widen to `*.vercel.app`: that is
# every Vercel deployment on the internet. The team slug is the boundary --
# only this Vercel team can create hostnames ending in
# `-jameslk3s-projects.vercel.app`.
PREVIEW_ORIGIN_REGEX = r"^https://courtvision-[a-z0-9-]+-jameslk3s-projects\.vercel\.app$"


# One explicit origin: scheme, host (or bracketed IPv6), optional port -- no
# path, no wildcard. `allow_credentials=True` below means anything listed can
# make authenticated requests, so "*" must never get in.
_ORIGIN_RE = re.compile(r"^https?://(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?$")


def extra_origins() -> list[str]:
    """
    Origins added for one process by `CORS_EXTRA_ORIGINS` (comma-separated),
    for a dev server reached from another device -- a phone on the LAN at
    `http://10.0.0.51:3000`, a tunnel hostname. Local dev only by intent:
    nothing sets it on Railway, and the static list above stays the record of
    what production trusts. An entry that is not an explicit origin (a "*",
    a path, a bare host) fails startup rather than widening the allowlist.
    """
    raw = os.environ.get("CORS_EXTRA_ORIGINS", "")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    bad = [o for o in origins if not _ORIGIN_RE.fullmatch(o)]
    if bad:
        raise ValueError(
            "CORS_EXTRA_ORIGINS must list explicit origins like http://10.0.0.51:3000; "
            f"rejected: {', '.join(bad)}"
        )
    return origins


_allowed_origins: Optional[frozenset[str]] = None


def cors_allows(origin: str) -> bool:
    """Whether CORS lets `origin` read this API's answers (the list, extras and previews below)."""
    global _allowed_origins
    if _allowed_origins is None:
        _allowed_origins = frozenset([*ALLOWED_ORIGINS, *extra_origins()])
    return origin in _allowed_origins or re.fullmatch(PREVIEW_ORIGIN_REGEX, origin) is not None


def setup_middleware(app: FastAPI) -> None:
    """Register the exception handlers and CORS."""
    for exc_class in (AppError, StarletteHTTPException, RequestValidationError, OperationalError, InterfaceError, Exception):
        app.add_exception_handler(exc_class, handle_error)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[*ALLOWED_ORIGINS, *extra_origins()],
        allow_origin_regex=PREVIEW_ORIGIN_REGEX,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After", "ETag", CORRELATION_HEADER, ERROR_CODE_HEADER],
        # How long a browser may reuse a preflight. Starlette's default is 600 s,
        # so a return visit more than 10 minutes later paid one extra round trip
        # (~90 ms from the West Coast) per wave of new URLs, and Chrome keys the
        # cache by full URL, so each per-day lineup URL has its own. 7200 s is
        # Chrome's cap (Firefox allows a day).
        max_age=7200,
    )
