"""
Notification Models

Models for user notification preferences and notification logs.
Used by the lineup alerts feature to track preferences and dedup notifications.
"""

import uuid
from datetime import datetime

from peewee import (
    AutoField,
    BooleanField,
    CharField,
    DateField,
    DateTimeField,
    ForeignKeyField,
    IntegerField,
    TextField,
    UUIDField,
)

from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel
from cv_core.db.models.users import User


class NotificationPreference(BaseModel):
    """
    Per-user notification preferences.

    Controls which lineup alert types are enabled and timing configuration.
    One row per user (unique constraint on user FK).
    """

    id = AutoField(primary_key=True)
    user = ForeignKeyField(User, unique=True, on_delete="CASCADE", backref="notification_prefs")
    lineup_alerts_enabled = BooleanField(default=True)
    alert_minutes_before = IntegerField(default=90)
    # Auto-set my lineup: apply the fill plan before tip-off instead of only emailing it.
    # Since migration 0049 the Account desk sets this and the levels below per team only
    # (each team's override); the account's stay at their defaults (off), which is where a
    # team without its own value, a team added later, starts.
    auto_lineup_enabled = BooleanField(default=False)
    # Late scratches below AI (migration 0047): off | notify (email the swap) | act (make it)
    late_scratch_level = CharField(max_length=8, default="off")
    # Daily actions below AI (migration 0057): off | act (make the Week desk's IR moves and fill
    # open roster spots, never dropping anyone); notify is stored by nothing yet
    daily_actions_level = CharField(max_length=8, default="off")
    email = CharField(max_length=255, null=True)
    # How the account's alerts go out (migration 0074): email | push | both, or None until the
    # account picks (it emails). The first device to turn push on for an account that never
    # picked sets both; push with no device left emails.
    delivery = CharField(max_length=8, null=True)
    # A channel per kind of alert (migration 0076): {kind: off | email | push | both}, the kinds
    # being cv_core.alert_channels.KINDS. A kind left out (or NULL) goes by `delivery`.
    channels = BinaryJSONField(null=True, index=False)
    created_at = DateTimeField(default=datetime.utcnow)
    updated_at = DateTimeField(default=datetime.utcnow)

    class Meta:
        table_name = "notification_preferences"
        schema = "usr"

    def save(self, *args, **kwargs):
        """Override save to auto-update updated_at timestamp."""
        self.updated_at = datetime.utcnow()
        return super().save(*args, **kwargs)

    def __repr__(self):
        return (
            f"<NotificationPreference("
            f"user={self.user_id}, "
            f"alerts_enabled={self.lineup_alerts_enabled})>"
        )


class NotificationLog(BaseModel):
    """
    Log of sent (or attempted) notifications.

    Used for deduplication (unique index on user+team+type+date)
    and audit trail of all notification activity.
    """

    id = UUIDField(primary_key=True, default=uuid.uuid4)
    user = ForeignKeyField(User, on_delete="CASCADE", backref="notification_logs")
    team_id = IntegerField()
    notification_type = CharField(max_length=50)
    notification_date = DateField(index=True)
    alert_data = TextField(null=True)  # JSON of issues found
    status = CharField(max_length=20, default="pending")  # pending/sent/failed/skipped
    resend_message_id = CharField(max_length=100, null=True)
    error_message = TextField(null=True)
    created_at = DateTimeField(default=datetime.utcnow)
    sent_at = DateTimeField(null=True)

    class Meta:
        table_name = "notification_log"
        schema = "usr"
        indexes = (
            (("user", "team_id", "notification_type", "notification_date"), True),
        )

    def __repr__(self):
        return (
            f"<NotificationLog("
            f"user={self.user_id}, "
            f"team={self.team_id}, "
            f"type={self.notification_type}, "
            f"status={self.status})>"
        )


class NotificationTeamPreference(BaseModel):
    """
    Per-team notification preference overrides.

    All preference fields are nullable. None means inherit from the user's
    global NotificationPreference. Only non-None values override the global.
    Unique constraint on (user, team_id).
    """

    id = AutoField(primary_key=True)
    user = ForeignKeyField(User, on_delete="CASCADE", backref="team_notification_prefs")
    team_id = IntegerField()
    # All nullable — None = inherit from global NotificationPreference
    lineup_alerts_enabled = BooleanField(null=True, default=None)
    alert_minutes_before = IntegerField(null=True, default=None)
    auto_lineup_enabled = BooleanField(null=True, default=None)
    late_scratch_level = CharField(max_length=8, null=True, default=None)   # null = the account's
    daily_actions_level = CharField(max_length=8, null=True, default=None)  # null = the account's
    email = CharField(max_length=255, null=True, default=None)
    # The team's own channel per kind of alert (migration 0076); a kind left out (or NULL) goes by
    # the account's pick for it
    channels = BinaryJSONField(null=True, index=False)
    created_at = DateTimeField(default=datetime.utcnow)
    updated_at = DateTimeField(default=datetime.utcnow)

    class Meta:
        table_name = "notification_team_preferences"
        schema = "usr"
        indexes = ((("user", "team_id"), True),)

    def save(self, *args, **kwargs):
        self.updated_at = datetime.utcnow()
        return super().save(*args, **kwargs)

    def __repr__(self):
        return f"<NotificationTeamPreference(user={self.user_id}, team={self.team_id})>"


class PushSubscription(BaseModel):
    """
    A browser that turned push alerts on (migration 0074): its PushSubscription, the push
    service's endpoint and the browser's keys. The endpoint is the device: subscribing again
    replaces the row, and a push service answering 404 or 410 drops it.
    """

    id = AutoField(primary_key=True)
    user = ForeignKeyField(User, on_delete="CASCADE", backref="push_subscriptions")
    endpoint = TextField(unique=True)
    p256dh = TextField()
    auth = TextField()
    label = CharField(max_length=80, null=True)  # "iPhone", "Chrome on Mac"
    created_at = DateTimeField(default=datetime.utcnow)
    last_sent_at = DateTimeField(null=True)      # the last push a push service accepted
    failures = IntegerField(default=0)           # failed pushes in a row, the device not gone
    last_error = TextField(null=True)

    class Meta:
        table_name = "push_subscriptions"
        schema = "usr"

    def __repr__(self):
        return f"<PushSubscription(user={self.user_id}, id={self.id}, label={self.label!r})>"
