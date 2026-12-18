"""
Notification API Routes

Endpoints for managing notification preferences, and the devices that get alerts as push
notifications (migration 0074: the Account desk turns push on in a browser, tests it, turns it off).
Uses Clerk authentication (same as teams, matchups, etc.).
"""

import asyncio
from datetime import datetime, timezone
from typing import Optional

from cv_core.web_push import is_push_endpoint, vapid_public_key
from fastapi import APIRouter, Depends

from api.deps import UserContext, get_db_user
from core.errors import BadRequestError, NotFoundError
from core.settings import settings
from db.base import db, db_operation, run_db
from db.models.teams import Team
from db.models.notifications import NotificationPreference, NotificationTeamPreference, PushSubscription
from schemas.common import ApiStatus
from schemas.notifications import (
    NotificationPreferenceReq,
    NotificationPreferenceResp,
    NotificationPreferenceResponse,
    NotificationTeamPreferenceReq,
    NotificationTeamPreferenceResp,
    NotificationTeamPreferenceListResponse,
    NotificationTeamPreferenceSingleResponse,
    PushDeviceReq,
    PushDeviceResp,
    PushEndpointReq,
    PushStateResp,
    PushStateResponse,
    PushTestReq,
    PushTestResp,
    PushTestResponse,
)
from services.notification_service import PUSH_URL_TEAM, NotificationService

# Devices an account keeps; turning push on in one more drops the oldest
MAX_PUSH_DEVICES = 10


router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("/preferences", response_model=NotificationPreferenceResponse)
@db_operation("notifications.get_preferences")
def get_preferences(user: UserContext = Depends(get_db_user)):
    """Get the current user's notification preferences (or defaults)."""
    user_id = user.user_id

    prefs = (
        NotificationPreference.select()
        .where(NotificationPreference.user == user_id)
        .first()
    )

    if prefs:
        data = NotificationPreferenceResp(
            lineup_alerts_enabled=prefs.lineup_alerts_enabled,
            alert_benched_starters=prefs.alert_benched_starters,
            alert_active_non_playing=prefs.alert_active_non_playing,
            alert_injured_active=prefs.alert_injured_active,
            alert_minutes_before=prefs.alert_minutes_before,
            auto_lineup_enabled=prefs.auto_lineup_enabled,
            late_scratch_level=prefs.late_scratch_level,
            daily_actions_level=prefs.daily_actions_level,
            email=prefs.email,
            delivery=prefs.delivery or "email",
        )
    else:
        # Return defaults
        data = NotificationPreferenceResp()

    return NotificationPreferenceResponse(
        status=ApiStatus.SUCCESS,
        message="Notification preferences retrieved",
        data=data,
    )


@router.put("/preferences", response_model=NotificationPreferenceResponse)
@db_operation("notifications.update_preferences")
def update_preferences(
    req: NotificationPreferenceReq,
    user: UserContext = Depends(get_db_user),
):
    """Create or update notification preferences for the current user."""
    user_id = user.user_id

    prefs = (
        NotificationPreference.select()
        .where(NotificationPreference.user == user_id)
        .first()
    )

    if prefs:
        prefs.lineup_alerts_enabled = req.lineup_alerts_enabled
        prefs.alert_benched_starters = req.alert_benched_starters
        prefs.alert_active_non_playing = req.alert_active_non_playing
        prefs.alert_injured_active = req.alert_injured_active
        prefs.alert_minutes_before = req.alert_minutes_before
        prefs.auto_lineup_enabled = req.auto_lineup_enabled
        if req.late_scratch_level is not None:
            prefs.late_scratch_level = req.late_scratch_level
        if req.daily_actions_level is not None:
            prefs.daily_actions_level = req.daily_actions_level
        if req.delivery is not None:
            prefs.delivery = req.delivery
        prefs.email = req.email
        prefs.save()
    else:
        prefs = NotificationPreference.create(
            user=user_id,
            lineup_alerts_enabled=req.lineup_alerts_enabled,
            alert_benched_starters=req.alert_benched_starters,
            alert_active_non_playing=req.alert_active_non_playing,
            alert_injured_active=req.alert_injured_active,
            alert_minutes_before=req.alert_minutes_before,
            auto_lineup_enabled=req.auto_lineup_enabled,
            late_scratch_level=req.late_scratch_level or "off",
            daily_actions_level=req.daily_actions_level or "off",
            email=req.email,
            # Left out: not picked yet, so the first device still sets Both
            delivery=req.delivery,
        )

    data = NotificationPreferenceResp(
        lineup_alerts_enabled=prefs.lineup_alerts_enabled,
        alert_benched_starters=prefs.alert_benched_starters,
        alert_active_non_playing=prefs.alert_active_non_playing,
        alert_injured_active=prefs.alert_injured_active,
        alert_minutes_before=prefs.alert_minutes_before,
        auto_lineup_enabled=prefs.auto_lineup_enabled,
        late_scratch_level=prefs.late_scratch_level,
        daily_actions_level=prefs.daily_actions_level,
        email=prefs.email,
        delivery=prefs.delivery or "email",
    )

    return NotificationPreferenceResponse(
        status=ApiStatus.SUCCESS,
        message="Notification preferences updated",
        data=data,
    )


@router.get("/team-preferences", response_model=NotificationTeamPreferenceListResponse)
@db_operation("notifications.team_preferences")
def get_team_preferences(user: UserContext = Depends(get_db_user)):
    """List all team-level notification preference overrides for the current user."""
    user_id = user.user_id

    rows = list(
        NotificationTeamPreference.select()
        .where(NotificationTeamPreference.user == user_id)
    )

    data = [
        NotificationTeamPreferenceResp(
            team_id=row.team_id,
            has_override=True,
            lineup_alerts_enabled=row.lineup_alerts_enabled,
            alert_benched_starters=row.alert_benched_starters,
            alert_active_non_playing=row.alert_active_non_playing,
            alert_injured_active=row.alert_injured_active,
            alert_minutes_before=row.alert_minutes_before,
            auto_lineup_enabled=row.auto_lineup_enabled,
            late_scratch_level=row.late_scratch_level,
            daily_actions_level=row.daily_actions_level,
            email=row.email,
        )
        for row in rows
    ]

    return NotificationTeamPreferenceListResponse(
        status=ApiStatus.SUCCESS,
        message=f"Found {len(data)} team preference override(s)",
        data=data,
    )


@router.put("/team-preferences/{team_id}", response_model=NotificationTeamPreferenceSingleResponse)
@db_operation("notifications.upsert_team_preference")
def upsert_team_preference(
    team_id: int,
    req: NotificationTeamPreferenceReq,
    user: UserContext = Depends(get_db_user),
):
    """Create or update a team-level notification preference override."""
    user_id = user.user_id

    # Verify team belongs to user
    team = (
        Team.select()
        .where((Team.team_id == team_id) & (Team.user_id == user_id))
        .first()
    )
    if not team:
        return NotificationTeamPreferenceSingleResponse(
            status=ApiStatus.NOT_FOUND,
            message="Team not found",
            data=None,
        )

    # Upsert
    existing = (
        NotificationTeamPreference.select()
        .where(
            (NotificationTeamPreference.user == user_id)
            & (NotificationTeamPreference.team_id == team_id)
        )
        .first()
    )

    # Only the fields the caller actually sent are written, as the request model promises: an
    # omitted field keeps whatever the override already held, while an explicit null clears it
    # back to the global preference.
    supplied = req.model_dump(exclude_unset=True)

    if existing:
        for field, value in supplied.items():
            setattr(existing, field, value)
        existing.save()
        row = existing
    else:
        row = NotificationTeamPreference.create(user=user_id, team_id=team_id, **supplied)

    data = NotificationTeamPreferenceResp(
        team_id=row.team_id,
        has_override=True,
        lineup_alerts_enabled=row.lineup_alerts_enabled,
        alert_benched_starters=row.alert_benched_starters,
        alert_active_non_playing=row.alert_active_non_playing,
        alert_injured_active=row.alert_injured_active,
        alert_minutes_before=row.alert_minutes_before,
        auto_lineup_enabled=row.auto_lineup_enabled,
        late_scratch_level=row.late_scratch_level,
        daily_actions_level=row.daily_actions_level,
        email=row.email,
    )

    return NotificationTeamPreferenceSingleResponse(
        status=ApiStatus.SUCCESS,
        message="Team preference override saved",
        data=data,
    )


@router.delete("/team-preferences/{team_id}")
@db_operation("notifications.delete_team_preference")
def delete_team_preference(
    team_id: int,
    user: UserContext = Depends(get_db_user),
):
    """Delete a team-level override, reverting that team to global defaults."""
    user_id = user.user_id

    # Verify team belongs to user
    team = (
        Team.select()
        .where((Team.team_id == team_id) & (Team.user_id == user_id))
        .first()
    )
    if not team:
        return {"status": ApiStatus.NOT_FOUND.value, "message": "Team not found"}

    deleted = (
        NotificationTeamPreference.delete()
        .where(
            (NotificationTeamPreference.user == user_id)
            & (NotificationTeamPreference.team_id == team_id)
        )
        .execute()
    )

    if deleted:
        return {"status": ApiStatus.SUCCESS.value, "message": "Team preference override deleted"}
    else:
        return {"status": ApiStatus.NOT_FOUND.value, "message": "No override found for this team"}


# ------------------------------- push devices ------------------------------- #


def _public_key() -> Optional[str]:
    """The browser's applicationServerKey, derived from the server's VAPID key; None without one (or
    with one that can't be read: push stays off rather than failing the Account desk)."""
    key = settings.vapid_private_key
    if key is None:
        return None
    try:
        return vapid_public_key(key.get_secret_value())
    except Exception:
        return None


def _device(row: PushSubscription) -> PushDeviceResp:
    return PushDeviceResp(id=row.id, endpoint=row.endpoint, label=row.label, created_at=row.created_at,
                          last_sent_at=row.last_sent_at, failures=row.failures)


def _devices(user_id: int) -> list[PushSubscription]:
    return list(PushSubscription.select().where(PushSubscription.user == user_id).order_by(PushSubscription.id))


def _state(user_id: int) -> PushStateResp:
    prefs = NotificationPreference.get_or_none(NotificationPreference.user == user_id)
    public_key = _public_key()
    return PushStateResp(
        enabled=public_key is not None,
        public_key=public_key,
        delivery=(prefs.delivery if prefs is not None else None) or "email",
        devices=[_device(row) for row in _devices(user_id)],
    )


@router.get("/push", response_model=PushStateResponse)
@db_operation("notifications.push_state")
def get_push(user: UserContext = Depends(get_db_user)):
    """The account's push: whether the server can send it, the key a browser subscribes with, how its
    alerts go out (Email, Push or Both) and the devices that turned push on."""
    return PushStateResponse(status=ApiStatus.SUCCESS, message="Push state", data=_state(user.user_id))


@router.post("/push/devices", response_model=PushStateResponse)
@db_operation("notifications.push_add_device")
def add_push_device(req: PushDeviceReq, user: UserContext = Depends(get_db_user)):
    """Turn push on in this browser: store its subscription. The endpoint is the device, so the same
    browser subscribing again replaces its row (another account's included: the browser is now this
    one's, and starts afresh). The first device of an account that never picked a delivery sets Both,
    so nothing it got by email stops; the account keeps this device and its newest others, up to
    MAX_PUSH_DEVICES."""
    if _public_key() is None:
        raise BadRequestError("PUSH_OFF", "Push alerts aren't switched on for Court Vision yet")
    if not is_push_endpoint(req.endpoint):
        raise BadRequestError("PUSH_ENDPOINT", "That isn't a browser push service's address")
    user_id = user.user_id
    label = (req.label or "").strip()[:80] or None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with db.atomic():
        existing = PushSubscription.get_or_none(PushSubscription.endpoint == req.endpoint)
        if existing is None:
            device = PushSubscription.create(user=user_id, endpoint=req.endpoint, p256dh=req.p256dh,
                                             auth=req.auth, label=label)
        else:
            if existing.user_id != user_id:
                # Taken over from another account: none of that account's name for it or history
                existing.label, existing.created_at, existing.last_sent_at = label, now, None
            else:
                existing.label = label or existing.label
            existing.user = user_id
            existing.p256dh = req.p256dh
            existing.auth = req.auth
            existing.failures = 0
            existing.last_error = None
            existing.save()
            device = existing
        # One statement, so a device another request adds meanwhile is either among the newest it
        # reads or not seen at all, never deleted for being missing from an older list
        others = (PushSubscription.user == user_id) & (PushSubscription.id != device.id)
        newest = (PushSubscription.select(PushSubscription.id).where(others)
                  .order_by(PushSubscription.id.desc()).limit(MAX_PUSH_DEVICES - 1))
        PushSubscription.delete().where(others & PushSubscription.id.not_in(newest)).execute()

        # Both for an account that never picked: no row reads as lineup alerts off (data-platform's
        # lineup alerts and the GET above), so the row made here says so and turning push on changes
        # nothing but the delivery. Conditional writes, so a choice saved meanwhile stands.
        NotificationPreference.insert(
            user=user_id, lineup_alerts_enabled=False, delivery="both", created_at=now, updated_at=now,
        ).on_conflict_ignore().execute()
        NotificationPreference.update(delivery="both", updated_at=now).where(
            (NotificationPreference.user == user_id) & NotificationPreference.delivery.is_null()
        ).execute()
    return PushStateResponse(status=ApiStatus.SUCCESS, message="Push alerts on for this device",
                             data=_state(user_id))


@router.post("/push/devices/remove", response_model=PushStateResponse)
@db_operation("notifications.push_remove_device")
def remove_push_device(req: PushEndpointReq, user: UserContext = Depends(get_db_user)):
    """Turn push off for one of the account's devices (the browser unsubscribes itself). The delivery
    stays as chosen: Push with no device left emails."""
    PushSubscription.delete().where(
        (PushSubscription.user == user.user_id) & (PushSubscription.endpoint == req.endpoint)
    ).execute()
    return PushStateResponse(status=ApiStatus.SUCCESS, message="Push alerts off for that device",
                             data=_state(user.user_id))


def _test_targets(user_id: int, endpoint: Optional[str]) -> list[PushSubscription]:
    query = PushSubscription.select().where(PushSubscription.user == user_id)
    if endpoint is not None:
        query = query.where(PushSubscription.endpoint == endpoint)
    return list(query.order_by(PushSubscription.id))


@router.post("/push/test", response_model=PushTestResponse)
async def test_push(req: PushTestReq, user: UserContext = Depends(get_db_user)):
    """Send a test notification to one device (its endpoint) or every device of the account. A device
    its push service reports gone is dropped, as an alert's would be."""
    if _public_key() is None:
        raise BadRequestError("PUSH_OFF", "Push alerts aren't switched on for Court Vision yet")
    devices = await run_db("notifications.push_test_targets", _test_targets, user.user_id, req.endpoint)
    if not devices:
        raise NotFoundError("PUSH_NO_DEVICE", "No device has push alerts on" if req.endpoint is None
                            else "Push alerts aren't on for this device")
    service = NotificationService()
    payload = service.test_payload(url=PUSH_URL_TEAM)
    outcomes = await asyncio.to_thread(service.push_to, devices, payload)
    rows = await run_db("notifications.push_test_rows", _devices, user.user_id)
    data = PushTestResp(
        sent=sum(1 for o in outcomes if o.ok),
        failed=sum(1 for o in outcomes if not o.ok and not o.gone),
        gone=sum(1 for o in outcomes if o.gone),
        devices=[_device(row) for row in rows],
    )
    message = (f"Sent to {data.sent} device(s)" if data.sent
               else "The push service didn't take it" if data.failed else "That device has turned push off")
    return PushTestResponse(status=ApiStatus.SUCCESS, message=message, data=data)
