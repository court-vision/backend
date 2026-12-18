"""
Notification Schemas

Pydantic models for notification preferences and lineup check responses.
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

from schemas.common import ApiModel, BaseResponse

# The Late scratches row below AI (migration 0047): off, notify (email the swap a
# verdict change suggests) or act (make it on ESPN and email it)
LateScratchLevel = Literal["off", "notify", "act"]
# The Daily actions row below AI (migration 0057): off, or act (make the Week desk's IR
# moves and fill open roster spots, never dropping anyone). Its notify isn't built yet
DailyActionsLevel = Literal["off", "act"]
# How the account's alerts go out (migration 0074): email, push (to the devices that turned it
# on; with none left, email) or both
Delivery = Literal["email", "push", "both"]


# ------------------------------- Request Models ------------------------------- #


class NotificationPreferenceReq(ApiModel):
    """Request model for creating/updating notification preferences."""
    lineup_alerts_enabled: bool = True
    alert_benched_starters: bool = True
    alert_active_non_playing: bool = True
    alert_injured_active: bool = True
    alert_minutes_before: int = Field(default=90, ge=15, le=150)
    # Auto-set my lineup: apply the fill plan before tip-off instead of emailing it
    auto_lineup_enabled: bool = False
    # Left out, the stored level stays: a client that predates it can't reset it
    late_scratch_level: Optional[LateScratchLevel] = None
    daily_actions_level: Optional[DailyActionsLevel] = None
    email: Optional[str] = None
    # Left out, the stored choice stays (a client that predates push can't reset it)
    delivery: Optional[Delivery] = None


class PushDeviceReq(ApiModel):
    """A browser turning push alerts on: its PushSubscription (`subscription.toJSON()`'s endpoint
    and keys) and what to call it."""
    endpoint: str = Field(min_length=1, max_length=2048)
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=64)
    label: Optional[str] = Field(default=None, max_length=80)


class PushEndpointReq(ApiModel):
    """One of the user's devices, by its PushSubscription endpoint."""
    endpoint: str = Field(min_length=1, max_length=2048)


class PushTestReq(ApiModel):
    """A test push: to one device (its endpoint), or left out, to every device."""
    endpoint: Optional[str] = Field(default=None, max_length=2048)


# ------------------------------- Response Data Models ------------------------------- #


class NotificationPreferenceResp(ApiModel):
    """Notification preference data."""
    lineup_alerts_enabled: bool = False
    alert_benched_starters: bool = True
    alert_active_non_playing: bool = True
    alert_injured_active: bool = True
    alert_minutes_before: int = Field(default=90, ge=15, le=150)
    auto_lineup_enabled: bool = False
    late_scratch_level: LateScratchLevel = "off"
    daily_actions_level: DailyActionsLevel = "off"
    email: Optional[str] = None
    delivery: Delivery = "email"


class PushDeviceResp(ApiModel):
    """A device that turned push alerts on. `endpoint` lets a page tell its own browser's row."""
    id: int
    endpoint: str
    label: Optional[str] = None
    created_at: datetime
    last_sent_at: Optional[datetime] = None
    # Pushes that failed in a row without the push service saying the device is gone
    failures: int = 0


class PushStateResp(ApiModel):
    """The account's push: whether the server can send it, the key a browser subscribes with, how
    alerts go out, and its devices."""
    # The server has a VAPID key; without one push can't be turned on and every alert emails
    enabled: bool
    # The browser's applicationServerKey (base64url), derived from the server's key
    public_key: Optional[str] = None
    delivery: Delivery = "email"
    devices: list[PushDeviceResp] = Field(default_factory=list)


class PushTestResp(ApiModel):
    """What became of a test push: devices a push service took it for, failed, and dropped as gone."""
    sent: int = 0
    failed: int = 0
    gone: int = 0
    devices: list[PushDeviceResp] = Field(default_factory=list)


class NotificationTeamPreferenceReq(ApiModel):
    """Request model — all fields optional; only supplied fields are overridden."""
    lineup_alerts_enabled: Optional[bool] = None
    alert_benched_starters: Optional[bool] = None
    alert_active_non_playing: Optional[bool] = None
    alert_injured_active: Optional[bool] = None
    alert_minutes_before: Optional[int] = Field(default=None, ge=15, le=150)
    auto_lineup_enabled: Optional[bool] = None
    late_scratch_level: Optional[LateScratchLevel] = None
    daily_actions_level: Optional[DailyActionsLevel] = None
    email: Optional[str] = None


class NotificationTeamPreferenceResp(ApiModel):
    """Team-level notification preference override data."""
    team_id: int
    has_override: bool
    lineup_alerts_enabled: Optional[bool] = None
    alert_benched_starters: Optional[bool] = None
    alert_active_non_playing: Optional[bool] = None
    alert_injured_active: Optional[bool] = None
    alert_minutes_before: Optional[int] = None
    auto_lineup_enabled: Optional[bool] = None
    late_scratch_level: Optional[LateScratchLevel] = None
    daily_actions_level: Optional[DailyActionsLevel] = None
    email: Optional[str] = None


# ------------------------------- Response Wrappers ------------------------------- #


class NotificationPreferenceResponse(BaseResponse):
    """API response wrapper for notification preferences."""
    data: Optional[NotificationPreferenceResp] = None


class NotificationTeamPreferenceListResponse(BaseResponse):
    """API response wrapper for listing team preference overrides."""
    data: Optional[list[NotificationTeamPreferenceResp]] = None


class NotificationTeamPreferenceSingleResponse(BaseResponse):
    """API response wrapper for a single team preference override."""
    data: Optional[NotificationTeamPreferenceResp] = None


class PushStateResponse(BaseResponse):
    """API response wrapper for the account's push state."""
    data: Optional[PushStateResp] = None


class PushTestResponse(BaseResponse):
    """API response wrapper for a test push."""
    data: Optional[PushTestResp] = None
