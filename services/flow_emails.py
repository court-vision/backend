"""
What a team's owner is emailed about its pickups and stream lanes, once a flow's step has settled
something (services/pickup_flow.py, services/lane_flow.py):

- a pickup that settled (executed, skipped, failed, expired), unless its lane is desk-only. A
  deferred one waits silently;
- a stream lane that paused, or missed a day, unless the lane is desk-only. A switch is told by its
  pickup's result.

Never raises: the pickup or the lane decision has happened whatever happens here, so a failure costs
that one its email and nothing else. A late scratch's email is its own step's (services/late_scratch_flow.py),
to the same `recipient`.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from cv_core.logging import get_logger
from db.base import run_db
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.scheduled_pickup import LaneNotice, PickupResult
from services.notification_service import NotificationService

log = get_logger("flow_emails")

# Outcomes that end a pickup, and get an email
SETTLED_OUTCOMES = frozenset({"executed", "skipped", "failed", "expired"})


def recipient(user_id: int, team_id: int):
    """(user, team, prefs) for the email, or None when the row's owner is gone.

    The address is the one lineup alerts use for the team: the team's override email where it sets
    one, else the account preference's, else (NotificationService._recipient) the account's."""
    user = User.get_or_none(User.user_id == user_id)
    team = Team.get_or_none(Team.team_id == team_id)
    if user is None or team is None:
        return None
    prefs = NotificationPreference.get_or_none(NotificationPreference.user == user_id)
    team_pref = NotificationTeamPreference.get_or_none(
        (NotificationTeamPreference.user == user_id) & (NotificationTeamPreference.team_id == team_id)
    )
    if team_pref is not None and team_pref.email is not None:
        prefs = team_pref  # the notification service reads only prefs.email
    return user, team, prefs


async def pickup_result(result: PickupResult) -> bool:
    """Tell the owner what became of a pickup. True when an email (or push) went."""
    desk_only = result.lane is not None and result.lane.notify == "desk"
    if result.outcome not in SETTLED_OUTCOMES or desk_only:
        return False
    return await _email("scheduled_pickup", result.team_id, result.user_id,
                        NotificationService().send_scheduled_pickup_result, result.model_dump(mode="json"),
                        pickup_id=result.pickup_id)


async def lane_notice(notice: LaneNotice) -> bool:
    """Tell the owner what a lane's decision came to. True when an email (or push) went."""
    if notice.notify == "desk":
        return False
    return await _email("stream_lane", notice.team_id, notice.user_id,
                        NotificationService().send_stream_lane_notice, notice.model_dump(mode="json"),
                        lane_id=notice.lane_id)


async def _email(what: str, team_id: int, user_id: int, send: Callable[..., Any], body: dict[str, Any],
                 **ids: Any) -> bool:
    """The recipient's queries run on a pooled connection (run_db); the send itself is an outside call,
    off the loop."""
    try:
        found = await run_db("flow_emails.recipient", recipient, user_id, team_id)
        if found is None:
            log.warning(f"{what}_email_no_recipient", user_id=user_id, team_id=team_id, **ids)
            return False
        user, team, prefs = found
        sent = await asyncio.to_thread(send, user, team, body, prefs=prefs)
    except Exception as exc:  # the recipient's queries, or rendering the email
        log.warning(f"{what}_email_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}", **ids)
        return False
    if sent.muted:
        return False  # the owner picked Off for this kind of alert: nothing was sent, and nothing failed
    if not sent.success:
        log.warning(f"{what}_email_failed", team_id=team_id, error=sent.error, **ids)
    return sent.success
