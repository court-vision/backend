"""Whose a team or a draft room is, with what a request goes on to need of it.

A route asks through `api/deps.py`, which turns a team that isn't the caller's into a 404. A job, a flow's step and Dime ask here.
All Peewee work is materialized in the bounded DB executor: what comes back is an immutable context, never a live row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from peewee import JOIN

from cv_core.db.models.leagues import League
from cv_core.db.models.teams import Team
from cv_core.errors import BadRequestError, NotFoundError
from cv_core.sports import NBA, Sport, SportKey, get_sport, sport_of
from db.base import run_db
from db.models.drafts import DraftSession
from schemas.common import LeagueInfo
from schemas.draft import DraftStatus, DraftType
from schemas.league import LeagueDetail
from services.leagues.league_service import LeagueService
from services.leagues.team_service import TeamService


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
    sport: SportKey = "nba"                # its league's, or the one a room with no league was made for

    @property
    def league_size(self) -> Optional[int]:
        """Teams in the draft, from the pick order (None until one is known)."""
        return len(self.pick_order) or None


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


def sport_played(team: Any) -> Sport:
    """The sport a team plays: its league's, or what was saved with it while its league isn't stored. Or a draft
    room's, which says its own."""
    if isinstance(team, OwnedDraftSessionContext):
        return get_sport(team.sport)
    league = getattr(team, "league", None)
    if league is not None:
        return sport_of(league)
    try:
        stored = getattr(team, "league_info_json", None) or team.league_info       # a team's row calls it that
        return get_sport(json.loads(stored).get("sport"))
    except (AttributeError, KeyError, TypeError, ValueError):        # it says nothing that can be read: an old row
        return NBA


def refuse_other_sports(team: Any) -> None:
    """400 for a team or a draft room of a sport that what was asked for doesn't know yet: basketball is all it
    reads."""
    sport = sport_played(team)
    if sport is not NBA:
        raise BadRequestError("SPORT_NOT_SUPPORTED", f"This isn't there for {sport.name.lower()} yet.")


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
        sport=session.sport,
    )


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
