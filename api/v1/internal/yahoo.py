"""
Yahoo Fantasy Basketball API endpoints.

Handles the OAuth 2.0 flow and Yahoo Fantasy API integration. Provider failures
raise `cv_core.errors` AppErrors — 403 PROVIDER_AUTH_EXPIRED for a rejected token,
502/504 for a Yahoo outage, 503 YAHOO_NOT_CONFIGURED without client credentials —
and render through the global handlers. The OAuth callback is the one exception:
the browser is mid-redirect, so it sends the user back to the frontend (the
`return_to` path authorize was given, else the Account desk) with
`?yahoo_error=oauth_failed` and logs the cause instead of rendering an error body.
"""

from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from core.app_map_crawl import is_app_map_crawl
from core.clerk_auth import get_current_user
from cv_core.logging import get_logger
from core.settings import settings
from schemas.common import ApiStatus, BaseResponse
from services.leagues.yahoo_service import YahooService
from services.leagues.yahoo.oauth import SIGN_INS, record_no_tokens, record_not_authorized, safe_return_path
from services.leagues import credential_service
from services.accounts.user_sync_service import UserSyncService
from api.deps import UserContext, get_db_user
from cv_core.errors import AuthorizationError, BadRequestError, ProviderAuthError
from db.base import run_db

router = APIRouter(prefix="/yahoo", tags=["Yahoo Fantasy"])
log = get_logger("yahoo_api")


# ---------------------- Request/Response Models ---------------------- #

class YahooAuthUrlResponse(BaseResponse):
    """Response containing Yahoo OAuth authorization URL."""
    auth_url: Optional[str] = None


class YahooLeagueResponse(BaseModel):
    """Yahoo league information."""
    league_key: str
    league_id: str
    name: str
    season: str
    num_teams: int
    scoring_type: str


class YahooTeamResponse(BaseModel):
    """Yahoo team information."""
    team_key: str
    team_id: str
    name: str
    is_owned_by_current_login: bool


class YahooLeaguesResponse(BaseResponse):
    """Response containing user's Yahoo leagues."""
    leagues: Optional[list[YahooLeagueResponse]] = None


class YahooTeamsResponse(BaseResponse):
    """Response containing teams in a Yahoo league."""
    teams: Optional[list[YahooTeamResponse]] = None


DEFAULT_RETURN_PATH = "/account"


def _frontend_redirect(return_to: Optional[str], **params: str) -> RedirectResponse:
    """Redirect to a frontend path with URL-encoded query params appended.

    `return_to` is the path carried in the signed state (already checked by
    `safe_return_path` before it was signed, and checked again here since the
    state's payload is what the signature covers, not its meaning). It may hold
    a query of its own; the callback's parameters are added after it.
    """
    path = safe_return_path(return_to) or DEFAULT_RETURN_PATH
    query = "&".join(f"{key}={quote(str(value), safe='')}" for key, value in params.items())
    joiner = "&" if "?" in path else "?"
    return RedirectResponse(url=f"{settings.frontend_url}{path}{joiner}{query}")


# ---------------------- OAuth Endpoints ---------------------- #

@router.get("/authorize", response_model=YahooAuthUrlResponse)
async def yahoo_authorize(
    return_to: Optional[str] = Query(
        None,
        description=(
            "Frontend path the callback sends the browser back to, e.g. `/week`; "
            "a path on the app's own origin only (optionally with a query), at most "
            "200 characters. Anything else is ignored and the callback returns to "
            "the Account desk."
        ),
    ),
    current_user: dict = Depends(get_current_user),
    request: Request = None,
):
    """
    Initiate Yahoo OAuth flow.

    Returns the Yahoo authorization URL that the frontend should redirect to
    (503 YAHOO_NOT_CONFIGURED when the client credentials are missing). The
    callback lands on `return_to` with `?yahoo_connected=true&yahoo_connection=<id>`
    or `?yahoo_error=<code>` added.
    """
    clerk_user_id = current_user.get("clerk_user_id", "")
    # Connecting Yahoo is a write that starts with a GET, which the app map's
    # crawl guard lets through: refuse the crawl here and at the callback
    if is_app_map_crawl(request):
        log.info("app_map_write_refused", method="GET", path="/v1/internal/yahoo/authorize")
        raise AuthorizationError("APP_MAP_READ_ONLY", "The app map's crawl only reads")
    # Yahoo's OAuth state is keyed by the Clerk user id string, not usr.user_id
    auth_url, _state = YahooService.get_auth_url(clerk_user_id, return_to)
    return YahooAuthUrlResponse(
        status=ApiStatus.SUCCESS,
        message="Authorization URL generated",
        auth_url=auth_url
    )


@router.get("/callback")
async def yahoo_callback(
    code: Optional[str] = Query(None, description="Authorization code from Yahoo"),
    state: Optional[str] = Query(None, description="State token for CSRF protection"),
    error: Optional[str] = Query(None, description="Error code if authorization failed"),
    error_description: Optional[str] = Query(None, description="Error description"),
    request: Request = None,
):
    """
    Handle Yahoo OAuth callback.

    This endpoint is called by Yahoo after the user authorizes the app.
    It exchanges the authorization code for tokens and redirects to the frontend.
    Anybody can call it, so how it went is measured only with a state that we signed.
    """
    # Where to land: the path authorize was asked for, read from the signed
    # state. Yahoo echoes the state on a refusal too, so a decline goes back
    # to the same place; a missing or bad state falls back to the default.
    state_data = YahooService.validate_state(state) if state else None
    return_to = state_data.get("return_to") if state_data else None

    # The user declined, or Yahoo could not authorize
    if error:
        log.info("yahoo_oauth_denied", error=error)
        if state_data:
            record_not_authorized(error)
        return _frontend_redirect(return_to, yahoo_error=error_description or error)

    if not state_data:
        log.warning("yahoo_oauth_invalid_state")
        return _frontend_redirect(None, yahoo_error="invalid_state")
    if is_app_map_crawl(request):
        # The crawl never gets this far (authorize refuses it), but a callback
        # it lands on stores nothing either
        log.info("app_map_write_refused", method="GET", path="/v1/internal/yahoo/callback")
        return _frontend_redirect(return_to, yahoo_error="read_only")
    if not code:
        log.warning("yahoo_oauth_missing_code")
        return _frontend_redirect(return_to, yahoo_error="oauth_failed")

    try:
        tokens = await YahooService.exchange_code_for_tokens(code)
    except Exception as exc:  # mid-redirect: never render an error body, never echo the cause
        log.warning("yahoo_oauth_exchange_failed", error=type(exc).__name__,
                    error_code=getattr(exc, "error_code", None))
        record_no_tokens("connect", exc)
        return _frontend_redirect(return_to, yahoo_error="oauth_failed")

    # Yahoo names the account in the token response; when it does not, ask the
    # Fantasy API. That read is also the first thing the grant is used for, so
    # a refusal here is the one case worth naming: Yahoo issued the login, but
    # the app is not enabled for the Fantasy Sports API (its developer-console
    # permission, granted per app after the access review).
    try:
        guid = tokens.get("guid") or await YahooService.get_user_guid(tokens.get("access_token", ""))
    except ProviderAuthError:
        log.warning("yahoo_fantasy_not_authorized")
        SIGN_INS.failed("fantasy_not_authorized", step="connect")
        return _frontend_redirect(return_to, yahoo_error="fantasy_not_authorized")
    except Exception as exc:
        log.warning("yahoo_oauth_account_lookup_failed", error=type(exc).__name__,
                    error_code=getattr(exc, "error_code", None))
        SIGN_INS.failed(getattr(exc, "error_code", None) or type(exc).__name__, step="connect")
        return _frontend_redirect(return_to, yahoo_error="oauth_failed")

    if not guid:
        # A row with no account id is the pre-0025 shape: two such accounts
        # would share one row. Refuse rather than store what cannot be told apart.
        log.warning("yahoo_oauth_no_account_id")
        SIGN_INS.failed("no_account_id", step="connect")
        return _frontend_redirect(return_to, yahoo_error="no_account_id")

    # Tokens are stored server-side and the redirect carries only an opaque,
    # user-scoped connection id. They used to travel as query parameters, which
    # put long-lived Yahoo refresh tokens into browser history, the Referer
    # header, and every proxy and access log on the path.
    # `state_data["user_id"]` is the Clerk id — get_auth_url is called with
    # clerk_user_id, not the numeric usr.users key.
    # The row is keyed by the account guid from the token response, so one
    # Yahoo account is one row however often it reconnects, and it records
    # the scope Yahoo granted so a write is refused before it is tried.
    try:
        connection_id = await run_db(
            "yahoo.store_tokens", _store_tokens_for_clerk_user,
            state_data.get("user_id"), "yahoo",
            {
                "yahoo_access_token": tokens.get("access_token", ""),
                "yahoo_refresh_token": tokens.get("refresh_token", ""),
                "yahoo_token_expiry": tokens.get("token_expiry", ""),
            },
            guid,
            tokens.get("scope"),
        )
    except Exception:
        SIGN_INS.failed("not_stored", step="connect")
        raise
    if connection_id is None:
        # CREDENTIAL_KEYS unset: nothing can be stored, so the flow cannot
        # complete without putting tokens in the URL. Refuse rather than regress.
        log.error("yahoo_oauth_store_unavailable")
        SIGN_INS.failed("CREDENTIAL_KEYS isn't set", step="connect")
        return _frontend_redirect(return_to, yahoo_error="oauth_storage_unavailable")

    SIGN_INS.ok(step="connect")
    return _frontend_redirect(return_to, 
        yahoo_connected="true",
        yahoo_connection=str(connection_id),
    )


def _store_tokens_for_clerk_user(clerk_user_id: str, provider: str, secrets: dict,
                                 account: str, scope: Optional[str]):
    """Resolve the Clerk id to the local user, then store the tokens under it."""
    user = UserSyncService.get_or_create_user(clerk_user_id)
    return credential_service.store_provider_tokens(
        user.user_id, provider, secrets, account=account, scope=scope
    )


async def _access_token_for(user_id: int, connection_id: int) -> str:
    """Resolve an opaque connection id to its access token, scoped to the owner.

    A connection id is a small integer, so ownership is the access control: a
    row belonging to someone else resolves to nothing, not to their token.
    """
    secrets = await run_db(
        "yahoo.load_tokens", credential_service.load_provider_tokens, user_id, connection_id
    )
    token = (secrets or {}).get("yahoo_access_token")
    if not token:
        raise BadRequestError("YAHOO_CONNECTION_NOT_FOUND",
                              "Yahoo connection not found; reconnect your account")
    return token


# ---------------------- League/Team Discovery Endpoints ---------------------- #

@router.get("/leagues", response_model=YahooLeaguesResponse)
async def get_user_leagues(
    connection_id: int = Query(..., description="Opaque Yahoo connection id from the OAuth callback"),
    user: UserContext = Depends(get_db_user),
):
    """
    Get all Yahoo fantasy basketball leagues for the authenticated user.

    Takes the connection id issued by the callback rather than the access token
    itself, so no Yahoo credential ever appears in a URL. A rejected token is a
    403 PROVIDER_AUTH_EXPIRED; a Yahoo outage a 502/504.
    """
    access_token = await _access_token_for(user.user_id, connection_id)
    leagues = await YahooService.get_user_leagues(access_token)
    return YahooLeaguesResponse(
        status=ApiStatus.SUCCESS,
        message=f"Found {len(leagues)} leagues",
        leagues=[YahooLeagueResponse(**league) for league in leagues]
    )


@router.get("/teams", response_model=YahooTeamsResponse)
async def get_league_teams(
    connection_id: int = Query(..., description="Opaque Yahoo connection id from the OAuth callback"),
    league_key: str = Query(..., description="Yahoo league key"),
    user: UserContext = Depends(get_db_user),
):
    """
    Get all teams in a specific Yahoo league.

    Use this to let the user select which team they own.
    """
    access_token = await _access_token_for(user.user_id, connection_id)
    teams = await YahooService.get_user_teams(access_token, league_key)
    return YahooTeamsResponse(
        status=ApiStatus.SUCCESS,
        message=f"Found {len(teams)} teams",
        teams=[YahooTeamResponse(**team) for team in teams]
    )


# ---------------------- Token Management ---------------------- #
#
# `POST /refresh_token` was removed on 2026-08-28. It took a Yahoo refresh token
# — the longest-lived credential in the system — as a *query parameter*, and
# returned a fresh access and refresh token in the body. Nothing called it: token
# refresh happens inside YahooService._ensure_valid_token during ordinary calls,
# and the refreshed pair is persisted through credential_service. It was pure
# attack surface.
