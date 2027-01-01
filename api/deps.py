"""Detached authentication and ownership dependencies.

All Peewee work is materialized in the bounded DB executor. Request handlers
receive immutable contexts, never live ORM instances or lazy relationships.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import structlog
from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials

from core import app_keys, cv_tokens, guests as guest_key, rate_limit
from core.clerk_auth import get_current_user, refuse_app_map_writes, security
from cv_core.errors import AuthenticationError, NotFoundError
from db.base import run_db
from schemas.league import LeagueDetail
from services.accounts import cv_sign_in, guests
from services.leagues import league_open
from services.leagues.league_service import LeagueService
from services.leagues.owned_teams import (  # noqa: F401  (the routes take them from here)
    OwnedDraftSessionContext,
    OwnedTeamContext,
    _owned_session,
    ensure_team_owned,
    load_owned_league_info,
    load_session_league_info,
    refuse_other_sports,
    sport_played,
)
from services.accounts.user_sync_service import UserSyncService


@dataclass(frozen=True)
class UserContext:
    user_id: int


def _get_or_create_user_context(clerk_user_id: str | None, email: str | None) -> UserContext:
    user = UserSyncService.get_or_create_user(clerk_user_id, email)
    return UserContext(user_id=user.user_id)


async def signed_in_user(
    request: Request, credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> dict:
    """Who is signed in: a browser with Clerk's session token, a terminal with cv's own, or the iPhone app
    with its key. Or nobody, but a guest with the key to one league.

    The only place a cv token, the app's key or a guest's key is taken, and only for the routes that the
    terminal (core/cv_tokens.py), the app (core/app_keys.py) or a guest (core/guests.py) uses.
    """
    if credentials is not None and guest_key.is_guest_token(credentials.credentials):
        return await _guest(request, credentials.credentials)
    if credentials is not None and app_keys.is_app_key(credentials.credentials):
        return await _app(request, credentials.credentials)
    if credentials is None or not cv_tokens.is_cv_token(credentials.credentials):
        return await run_in_threadpool(get_current_user, credentials, request)
    # Who it is comes first, so a token that is no good learns nothing about the routes.
    cv_user = await run_db("auth.cv_token", cv_sign_in.user_of, credentials.credentials)
    if cv_user is None:
        raise AuthenticationError("CV_TOKEN_INVALID", "This terminal is signed out. Run cv login.")
    # The path the router matched on: `request.url` is built with the Host header, which the caller writes.
    cv_tokens.refuse_other_routes(request.method, request.scope["path"])
    refuse_app_map_writes(request)   # as for a Clerk session: whoever is signed in
    structlog.contextvars.bind_contextvars(cv_token_id=cv_user.token_id)
    request.state.cv_token_id = cv_user.token_id
    return {"clerk_user_id": cv_user.clerk_user_id, "email": None, "user_id": cv_user.user_id}


async def _app(request: Request, key: str) -> dict:
    # In the order cv's token is looked at, and for the same reasons.
    phone = await run_db("auth.app_key", cv_sign_in.user_of, key)
    if phone is None:
        raise AuthenticationError("APP_KEY_INVALID", "This phone is signed out. Sign in again.")
    app_keys.refuse_other_routes(request.method, request.scope["path"], phone.may_move)
    refuse_app_map_writes(request)
    structlog.contextvars.bind_contextvars(app_key_id=phone.token_id)
    request.state.app_key_id = phone.token_id
    return {"clerk_user_id": phone.clerk_user_id, "email": None, "user_id": phone.user_id}


async def _guest(request: Request, token: str) -> dict:
    # The path the router matched on, as for cv
    path = request.scope["path"]
    lane_plan = guest_key.LANE_PLAN.fullmatch(path) is not None
    await run_in_threadpool(rate_limit.count_guest_call, request, lane_plan=lane_plan)
    guest = await run_db("auth.guest", guests.user_of, token)
    if guest is None:
        raise AuthenticationError("GUEST_EXPIRED", "This league is no longer kept here. Add it again.")
    guest_key.refuse_other_routes(request.method, path)
    refuse_app_map_writes(request)
    guest_key.mark()
    request.state.guest = True
    if request.method != "DELETE":      # forgetting it works whatever became of the league
        await guests.stay(guest)
    return {"clerk_user_id": None, "email": None, "user_id": guest.user_id}


async def get_db_user(request: Request, current_user: dict = Depends(signed_in_user)) -> UserContext:
    if current_user.get("user_id") is not None:   # a cv token, the app's key or a guest's names its user's row
        user = UserContext(user_id=current_user["user_id"])
    else:
        user = await run_db(
            "auth.resolve_user",
            _get_or_create_user_context,
            current_user.get("clerk_user_id"),
            current_user.get("email"),
        )
    structlog.contextvars.bind_contextvars(user_id=user.user_id)
    request.state.user_id = user.user_id
    return user


def _as_owned_team_context(team: object, user_id: int) -> OwnedTeamContext:
    """Detach legacy repository/test rows at the dependency boundary."""
    if isinstance(team, OwnedTeamContext):
        return team
    raw_info = getattr(team, "league_info_json", getattr(team, "league_info", "{}"))
    league_id = getattr(team, "league_id", None)
    league_value = getattr(team, "league", None)
    if league_value is not None and not isinstance(league_value, LeagueDetail):
        league_value = LeagueService.to_detail(league_value, LeagueService.preview_of(raw_info))
    return OwnedTeamContext(
        team_id=int(getattr(team, "team_id")),
        user_id=user_id,
        league_info_json=raw_info,
        league_id=league_id,
        league=league_value,
    )


async def get_team_of_any_sport(team_id: int, user: UserContext = Depends(get_db_user)) -> OwnedTeamContext:
    """The caller's team, for a route that goes by the league's sport (services/sports/). Every other route
    takes `get_owned_team`, so a new sport's team is refused wherever nobody has thought of it."""
    team = await run_db("auth.owned_team", ensure_team_owned, team_id, user.user_id)
    if team is None:
        raise NotFoundError("TEAM_NOT_FOUND", "Team not found")
    owned = _as_owned_team_context(team, user.user_id)
    league_open.opened(owned.league)
    return owned


async def get_owned_team(team: OwnedTeamContext = Depends(get_team_of_any_sport)) -> OwnedTeamContext:
    """The caller's basketball team."""
    refuse_other_sports(team)
    return team


async def get_owned_session(
    session_id: int, user: UserContext = Depends(get_db_user)
) -> OwnedDraftSessionContext:
    session = await run_db("auth.owned_session", _owned_session, session_id, user.user_id)
    if session is None:
        raise NotFoundError("DRAFT_SESSION_NOT_FOUND", "Draft session not found")
    return session


async def get_basketball_session(
    session: OwnedDraftSessionContext = Depends(get_owned_session),
) -> OwnedDraftSessionContext:
    """The caller's draft room, for what knows basketball alone."""
    refuse_other_sports(session)
    return session
