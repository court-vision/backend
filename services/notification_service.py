"""
Notification Service: the alert sender (cv_core.notifications) with this service's settings and tables.

What every alert says, the channel it goes by (the owner's pick for its kind of alert) and how it
is sent (Resend, web push) live in cv-core, one copy for the backend and the data platform. What
cv-core can't hold is here: the settings it reads, and `PeeweeAlertStore`, its reads and writes in
usr.notification_preferences, usr.notification_team_preferences and usr.push_subscriptions.

Mirrored byte-for-byte between backend and data-platform (scripts/check_backend_mirror.py).
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from cv_core import notifications as _sender
from cv_core.notifications import (  # noqa: F401 (the names callers import from here)
    AUTO_LINEUP_DISCLAIMER,
    PUSH_URL_AUTOMATION,
    PUSH_URL_TEAM,
    SIGNATURE,
    UNVERIFIED_SUFFIX,
    VERDICT_SOURCES,
    NotificationResult,
)

from core.settings import settings


@contextmanager
def _db():
    """A connection for the sender's queries: the caller's when it holds one on this thread (a
    data-platform pipeline), else one from the pool for just these queries (the backend sends from
    a worker thread)."""
    from db.base import db

    opened = db.is_closed()
    if opened:
        db.connect()
    try:
        yield
    finally:
        if opened:
            db.close()


class PeeweeAlertStore:
    """The sender's view of the database (cv_core.notifications.AlertStore)."""

    def picks(self, user_id: int, team_id: Optional[int]) -> tuple[Any, Any, Optional[str]]:
        from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference

        with _db():
            prefs = NotificationPreference.get_or_none(NotificationPreference.user == user_id)
            team = None
            if team_id is not None:
                team = NotificationTeamPreference.get_or_none(
                    (NotificationTeamPreference.user == user_id) & (NotificationTeamPreference.team_id == team_id)
                )
        return getattr(team, "channels", None), getattr(prefs, "channels", None), getattr(prefs, "delivery", None)

    def devices(self, user_id: int) -> list:
        from cv_core.db.models.notifications import PushSubscription

        with _db():
            return list(PushSubscription.select().where(PushSubscription.user == user_id).order_by(PushSubscription.id))

    def record_pushes(self, devices: list, outcomes: list) -> None:
        from cv_core.db.models.notifications import PushSubscription

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with _db():
            for device, outcome in zip(devices, outcomes):
                # The row as it was sent to: one re-subscribed since (new keys) or taken over by
                # another account is a new enrollment this answer says nothing about
                sent_to = ((PushSubscription.id == device.id) & (PushSubscription.user == device.user_id)
                           & (PushSubscription.p256dh == device.p256dh))
                if outcome.gone:
                    PushSubscription.delete().where(sent_to).execute()
                elif outcome.ok:
                    PushSubscription.update(last_sent_at=now, failures=0, last_error=None).where(sent_to).execute()
                else:
                    PushSubscription.update(
                        failures=PushSubscription.failures + 1,
                        last_error=(outcome.error or f"HTTP {outcome.status}")[:500],
                    ).where(sent_to).execute()


class NotificationService(_sender.NotificationService):
    """The sender with this service's settings (read when it is made) and tables."""

    def __init__(self):
        super().__init__(
            store=PeeweeAlertStore(),
            resend_api_key=getattr(settings, "resend_api_key", None),
            from_email=getattr(settings, "notification_from_email", None),
            vapid_private_key=getattr(settings, "vapid_private_key", None),
            vapid_subject=getattr(settings, "vapid_subject", None),
        )
