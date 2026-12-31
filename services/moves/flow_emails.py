"""
What a team's owner is told about its pickups and stream lanes, once a flow's step has settled
something (services/steps/pickup_flow.py, services/steps/lane_flow.py):

- a pickup that settled (executed, skipped, failed, expired), unless its lane is desk-only. A
  deferred one waits silently;
- a stream lane that paused, or missed a day, unless the lane is desk-only. A switch is told by its
  pickup's result.

By email or push, as they picked for that kind of alert (services/clients/notifier_client.py). Never raises: the
pickup or the lane decision has happened whatever happens here, so a failure costs that one its alert
and nothing else. A late scratch's is told by its own step (services/steps/late_scratch_flow.py), through the
same `tell`.
"""

from __future__ import annotations

from typing import Any, Callable, Optional
from uuid import uuid4

from cv_core import notifications
from cv_core.db.models.teams import Team
from cv_core.logging import get_logger
from cv_core.notifications import Alert
from db.base import run_db
from schemas.scheduled_pickup import LaneNotice, PickupResult
from services.clients import notifier_client

log = get_logger("flow_emails")

# Outcomes that end a pickup, and are told
SETTLED_OUTCOMES = frozenset({"executed", "skipped", "failed", "expired"})


def _team(team_id: int) -> Optional[Team]:
    return Team.get_or_none(Team.team_id == team_id)


async def tell(what: str, user_id: int, team_id: int, key: str, words: Callable[[Team], Alert], **ids: Any) -> bool:
    """Tell a team's owner one thing, in the `words` for the team. True when an email or a push went. `what` starts the
    names of its log lines and `ids` go in them; `key` is the alert's own (notifier_client.alert)."""
    try:
        team = await run_db("flow_emails.team", _team, team_id)
        if team is None:
            log.warning(f"{what}_email_no_recipient", user_id=user_id, team_id=team_id, **ids)
            return False
        sent = await notifier_client.alert(user_id, key, words(team))
    except Exception as exc:  # the team's query, or the words
        log.warning(f"{what}_email_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}", **ids)
        return False
    if not sent.success:
        log.warning(f"{what}_email_failed", team_id=team_id, error=sent.error, **ids)
    # Picked Off for this kind of alert: nothing was sent, and nothing failed
    return sent.success and not sent.muted


async def pickup_result(result: PickupResult) -> bool:
    """Tell the owner what became of a pickup. True when an email or a push went."""
    desk_only = result.lane is not None and result.lane.notify == "desk"
    if result.outcome not in SETTLED_OUTCOMES or desk_only:
        return False
    return await tell("scheduled_pickup", result.user_id, result.team_id, f"pickup/{result.pickup_id}/{result.outcome}",
                      lambda team: notifications.scheduled_pickup(team, result.model_dump(mode="json")),
                      pickup_id=result.pickup_id)


async def lane_notice(notice: LaneNotice) -> bool:
    """Tell the owner what a lane's decision came to. True when an email or a push went."""
    if notice.notify == "desk":
        return False
    # A name of its own each time: a lane that was resumed may pause again the same day, for the same reason
    return await tell("stream_lane", notice.user_id, notice.team_id, f"lane/{notice.lane_id}/{uuid4()}",
                      lambda team: notifications.stream_lane(team, notice.model_dump(mode="json")), lane_id=notice.lane_id)
