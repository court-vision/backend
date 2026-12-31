"""Detached authentication and ownership dependencies.

All Peewee work is materialized in the bounded DB executor. Request handlers
receive immutable contexts, never live ORM instances or lazy relationships.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

import structlog
from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials
from peewee import JOIN

from core import app_keys, cv_tokens, guests as guest_key, rate_limit
from core.clerk_auth import get_current_user, refuse_app_map_writes, security
from cv_core.errors import AuthenticationError, BadRequestError, NotFoundError
from cv_core.sports import NBA, Sport, get_sport, sport_of
from db.base import run_db
from cv_core.db.models.teams import Team
from cv_core.db.models.leagues import League
from db.models.drafts import DraftSession
from schemas.common import LeagueInfo
from schemas.draft import DraftStatus, DraftType
from schemas.league import LeagueDetail
from services import cv_sign_in, guests, league_open
from services.league_service import LeagueService
from services.team_service import TeamService
from services.user_sync_service import UserSyncService


@dataclass(frozen=True)
class UserContext:
    user_id: int


@dataclass(frozen=True)
class OwnedTeamContext:
    team_id: int
    user_id: int
    league_info_json: str
    league_id: Optional[int]
    league: Optional[LeagueDetail]


@dataclass(frozen=True)
class OwnedDraftSessionContext:
    """A draft session the caller owns, detached, with its league already loaded.

    Carrying the league here is what lets a board request resolve its scoring
    without a second trip to the database — the `get_owned_team` bargain.
    """

    session_id: int
    user_id: int
    team_id: Optional[int]
    league_id: Optional[int]
    league: Optional[LeagueDetail]
    kind: str
    status: DraftStatus
    draft_type: DraftType
    pick_order: tuple[int, ...]
    my_slot: Optional[int]
    rounds: Optional[int]
    punts: tuple[str, ...] = ()
    scoring_format: Optional[str] = None   # points | categories, only when there is no league
    espn_league_id: Optional[int] = None   # the ESPN draft the room follows, when it does

    @property
    def league_size(self) -> Optional[int]:
        """Teams in the draft, from the pick order (None until one is known)."""
        return len(self.pick_order) or None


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


def _owned_team(team_id: int, user_id: int) -> Optional[OwnedTeamContext]:
    team = (
        Team.select(Team, League)
        .join(League, JOIN.LEFT_OUTER)
        .where((Team.team_id == team_id) & (Team.user_id == user_id))
        .first()
    )
    if team is None:
        return None
    league = None
    if team.league_id is not None:
        league = LeagueService.to_detail(team.league, LeagueService.preview_of(team.league_info))
    return OwnedTeamContext(
        team_id=team.team_id,
        user_id=user_id,
        league_info_json=team.league_info,
        league_id=team.league_id,
        league=league,
    )


def ensure_team_owned(team_id: int, user_id: int) -> Optional[OwnedTeamContext]:
    """Synchronous repository primitive; call it through `run_db` from async code."""
    return _owned_team(team_id, user_id)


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


def sport_played(team: Any) -> Sport:
    """The sport a team plays: its league's, or what was saved with it while its league isn't stored."""
    league = getattr(team, "league", None)
    if league is not None:
        return sport_of(league)
    try:
        stored = getattr(team, "league_info_json", None) or team.league_info       # a team's row calls it that
        return get_sport(json.loads(stored).get("sport"))
    except (AttributeError, KeyError, TypeError, ValueError):        # it says nothing that can be read: an old row
        return NBA


def refuse_other_sports(team: Any) -> None:
    """400 for a team of a sport that what was asked for doesn't know yet: basketball is all it reads."""
    sport = sport_played(team)
    if sport is not NBA:
        raise BadRequestError("SPORT_NOT_SUPPORTED", f"This isn't there for {sport.name.lower()} yet.")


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


def _owned_session(session_id: int, user_id: int) -> Optional[OwnedDraftSessionContext]:
    """Ownership is `session.user_id == user`; someone else's session is a 404,
    not a 403 (the established idiom for teams)."""
    session = (
        DraftSession.select(DraftSession, League)
        .join(League, JOIN.LEFT_OUTER)
        .where((DraftSession.id == session_id) & (DraftSession.user == user_id))
        .first()
    )
    if session is None:
        return None

    league = None
    if session.league_id is not None:
        # A team's `scoring_preview` overrides the league's real format. A room
        # without a team has no preview -- and no league either, so it carries
        # its own `scoring_format` instead (see `resolve_scoring_for_room`).
        preview = None
        if session.team_id is not None:
            team = Team.get_or_none(Team.team_id == session.team_id)
            preview = LeagueService.preview_of(team.league_info) if team is not None else None
        league = LeagueService.to_detail(session.league, preview)

    order = tuple(int(t) for t in (session.pick_order or []) if isinstance(t, (int, float)))
    return OwnedDraftSessionContext(
        session_id=session.id,
        user_id=user_id,
        team_id=session.team_id,
        league_id=session.league_id,
        league=league,
        kind=session.kind,
        status=session.status,
        draft_type=session.draft_type,
        pick_order=order,
        my_slot=session.my_slot,
        rounds=session.rounds,
        punts=tuple(str(k) for k in (session.punts or []) if isinstance(k, str)),
        scoring_format=session.scoring_format,
        espn_league_id=session.espn_league_id,
    )


async def get_owned_session(
    session_id: int, user: UserContext = Depends(get_db_user)
) -> OwnedDraftSessionContext:
    session = await run_db("auth.owned_session", _owned_session, session_id, user.user_id)
    if session is None:
        raise NotFoundError("DRAFT_SESSION_NOT_FOUND", "Draft session not found")
    return session


def _hydrate_owned_league_info(team_id: int, user_id: int) -> LeagueInfo:
    team = Team.get_or_none((Team.team_id == team_id) & (Team.user_id == user_id))
    if team is None:
        raise NotFoundError("TEAM_NOT_FOUND", "Team not found")
    return TeamService.deserialize_league_info(json.loads(team.league_info), team)


async def load_owned_league_info(team: OwnedTeamContext) -> LeagueInfo:
    return await run_db(
        "teams.hydrate_provider_credentials",
        _hydrate_owned_league_info,
        team.team_id,
        team.user_id,
    )


async def load_session_league_info(session: OwnedDraftSessionContext) -> LeagueInfo:
    """The provider credentials behind a draft session's team.

    Same hydration as `load_owned_league_info`, reached from a session rather
    than a team, and called only where the credentials are actually used —
    importing a finished draft is the one draft path that talks to a provider.
    A room with no team (a mock) has nothing to hydrate and says so here rather
    than failing inside the import.
    """
    if session.team_id is None:
        raise BadRequestError(
            "IMPORT_NEEDS_TEAM",
            "This room has no linked team, so there is no league to import a draft from",
        )
    return await run_db(
        "teams.hydrate_provider_credentials",
        _hydrate_owned_league_info,
        session.team_id,
        session.user_id,
    )
