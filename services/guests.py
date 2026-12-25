"""
Guests: somebody looking at their own league without an account (Backboard row `open-without-sign-in`).

They paste a link to their ESPN league and pick their team. If ESPN shows the league to anybody, that is
all it takes: they get a user and a team like everybody else, so each desk reads theirs the way it reads
any other, and a key for their browser in place of a sign-in. The row in `usr.guests` says it is a guest.

- The key is stored as a hash and handed over once. What it reaches, reads only, is core/guests.py.
- Nothing works for a guest in the background: no alerts, no nightly snapshots, no word to the flows
  that a team was added.
- A guest who stays away for `IDLE` is deleted, team and all, by the daily sweep (services/retention_flow.py).
  So is one who asks for it.

A private league ends here: ESPN shows it only to its members, which takes an account and their sign-in.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from core.guests import TOKEN_PREFIX
from core.settings import settings
from cv_core.db.models.guests import Guest
from cv_core.db.models.users import User
from cv_core.errors import AuthorizationError, BadRequestError, NotFoundError, ProviderAuthError
from cv_core.logging import get_logger
from db.base import db, run_db
from schemas.common import FantasyProvider, LeagueInfo
from schemas.guest import GuestLeague, GuestLeagueTeam, GuestStarted
from services.espn_service import EspnService
from services.league_service import LeagueService
from services.team_service import TeamService

log = get_logger("guests")

IDLE = timedelta(days=14)
# `last_used_at` is written at most this often: an open desk calls every few seconds
USED_EVERY = timedelta(minutes=5)
UNNAMED = "-"       # until ESPN has said what the team is called
# All a guest's league takes: the teams' names, and the settings its scoring comes from
VIEWS = ["mTeam", "mSettings"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(token: str) -> str:
    # 256 random bits, so a plain hash is enough: there is nothing to guess.
    return hashlib.sha256(token.encode()).hexdigest()


# ---- The league, as ESPN shows it to anybody ----

async def _read(info: LeagueInfo) -> dict:
    try:
        return await EspnService.fetch_league(info, VIEWS)
    except ProviderAuthError as refused:
        raise AuthorizationError(
            "GUEST_LEAGUE_PRIVATE",
            "ESPN keeps this league private. Make an account and connect ESPN to see it here.",
        ) from refused
    except BadRequestError as unknown:
        raise NotFoundError(
            "GUEST_LEAGUE_NOT_FOUND",
            f"ESPN has no basketball league {info.league_id} this season. Check the link.",
        ) from unknown


def _info(league_id: int, team_id: Optional[int] = None) -> LeagueInfo:
    return LeagueInfo(provider=FantasyProvider.ESPN, league_id=league_id, year=settings.espn_year,
                      team_name=UNNAMED, league_name=None, espn_team_id=team_id)


def _league_name(payload: dict) -> str:
    return ((payload.get("settings") or {}).get("name") or "").strip()


async def look(league_id: int) -> GuestLeague:
    """The league's teams, for the visitor to say which is theirs."""
    payload = await _read(_info(league_id))
    teams = [GuestLeagueTeam(espn_team_id=int(t["id"]), name=(t.get("name") or "").strip() or f"Team {t['id']}")
             for t in payload["teams"] if t.get("id") is not None]
    return GuestLeague(league_id=league_id, name=_league_name(payload) or f"League {league_id}",
                       teams=sorted(teams, key=lambda t: t.name.casefold()))


async def start(league_id: int, espn_team_id: int) -> GuestStarted:
    """A guest of this team, and the key to its pages."""
    info = _info(league_id, espn_team_id)
    payload = await _read(info)
    if EspnService.resolve_team(info, payload["teams"]) is None or info.espn_team_id != espn_team_id:
        raise NotFoundError("GUEST_TEAM_NOT_FOUND", "That team isn't in this league any more. Pick again.")
    if info.team_name == UNNAMED:
        info.team_name = f"Team {espn_team_id}"
    info.league_name = _league_name(payload) or None
    token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    user_id, team_id = await run_db("guests.create", _create, token, info, payload["teams"])
    await LeagueService.sync_for_team(team_id, info, espn_payload=payload)
    log.info("guest_started", user_id=user_id, team_id=team_id)
    return GuestStarted(token=token, team_id=team_id, idle_days=IDLE.days)


def _create(token: str, info: LeagueInfo, teams: list[dict]) -> tuple[int, int]:
    now = _now()
    with db.atomic():
        # usr.users wants an address. `.invalid` is reserved: no one can have it, so no account ever links to it.
        user = User.create(email=f"guest-{secrets.token_hex(16)}@guest.invalid",
                           created_at=now.replace(tzinfo=None))
        # Before the team: the trigger that times a new team's alerts passes over a guest's (migration 0091)
        Guest.create(user=user.user_id, token_hash=_hash(token), created_at=now, last_used_at=now)
        saved = TeamService._create_or_find(user.user_id, f"{info.league_id}{info.team_name}", info, teams)
    return user.user_id, saved.team_id


# ---- The key ----

@dataclass(frozen=True)
class GuestUser:
    user_id: int


def user_of(token: str) -> Optional[GuestUser]:
    """Whose key it is. None: it was forgotten, or went unused for too long."""
    now = _now()
    row = Guest.get_or_none((Guest.token_hash == _hash(token)) & (Guest.last_used_at > now - IDLE))
    if row is None:
        return None
    if row.last_used_at <= now - USED_EVERY:
        Guest.update(last_used_at=now).where(Guest.user == row.user_id).execute()
    return GuestUser(user_id=row.user_id)


# ---- The end of a guest ----

def forget(user_id: int) -> bool:
    """Delete this guest now. Never an account: only a user with a guest's row goes."""
    return _delete(Guest.user == user_id) > 0


def drop_idle() -> int:
    """Delete every guest who has stayed away for `IDLE`."""
    dropped = _delete(Guest.last_used_at <= _now() - IDLE)
    if dropped:
        log.info("guests_dropped", guests=dropped)
    return dropped


def _delete(which) -> int:
    # The team, and whatever hangs off it, goes with the user (ON DELETE CASCADE)
    return User.delete().where(User.user_id.in_(Guest.select(Guest.user).where(which))).execute()
