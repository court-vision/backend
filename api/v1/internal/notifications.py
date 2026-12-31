"""
Notification API Routes

Endpoints for managing notification preferences, and the devices that get alerts as push
notifications (migration 0074: the Account desk turns push on in a browser, tests it, turns it off).
A save of preferences goes through services/steps/settings_flow.py, since what is due on a team rests on them.
Uses Clerk authentication (same as teams, matchups, etc.).
"""

import asyncio
from datetime import datetime, timezone
from typing import Optional

from cv_core.alert_channels import check_channels, parse_channels
from fastapi import APIRouter, Depends

from api.deps import UserContext, get_db_user
from cv_core.errors import BadRequestError, NotFoundError
from db.base import db, db_operation, run_db
from cv_core.db.models.teams import Team
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference, PushSubscription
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
from services.steps import settings_flow
from services.clients.notifier_client import NotifierUnavailable, can_send, push_key, push_key_if_read, try_device
from services.clients.push_endpoints import is_push_endpoint

# Devices an account keeps; turning push on in one more drops the oldest
MAX_PUSH_DEVICES = 10


router = APIRouter(prefix="/notifications", tags=["notifications"])


def _picks(stored: Optional[dict]) -> dict[str, str]:
    """The channel picks of a row in the table's order (the column keeps its own)."""
    return check_channels(parse_channels(stored))


def _prefs_resp(prefs: NotificationPreference) -> NotificationPreferenceResp:
    return NotificationPreferenceResp(
        lineup_alerts_enabled=prefs.lineup_alerts_enabled,
        alert_minutes_before=prefs.alert_minutes_before,
        auto_lineup_enabled=prefs.auto_lineup_enabled,
        late_scratch_level=prefs.late_scratch_level,
        daily_actions_level=prefs.daily_actions_level,
        email=prefs.email,
        delivery=prefs.delivery or "email",
        channels=_picks(prefs.channels),
    )


def _team_resp(row: NotificationTeamPreference) -> NotificationTeamPreferenceResp:
    return NotificationTeamPreferenceResp(
        team_id=row.team_id,
        has_override=True,
        lineup_alerts_enabled=row.lineup_alerts_enabled,
        alert_minutes_before=row.alert_minutes_before,
        auto_lineup_enabled=row.auto_lineup_enabled,
        late_scratch_level=row.late_scratch_level,
        daily_actions_level=row.daily_actions_level,
        email=row.email,
        channels=_picks(row.channels) or None,
    )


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

    # No row: the defaults
    data = _prefs_resp(prefs) if prefs else NotificationPreferenceResp()

    return NotificationPreferenceResponse(
        status=ApiStatus.SUCCESS,
        message="Notification preferences retrieved",
        data=data,
    )


def _account_row(user_id: int) -> Optional[NotificationPreference]:
    return NotificationPreference.get_or_none(NotificationPreference.user == user_id)


@router.put("/preferences", response_model=NotificationPreferenceResponse)
async def update_preferences(
    req: NotificationPreferenceReq,
    user: UserContext = Depends(get_db_user),
):
    """Create or update notification preferences for the current user."""
    user_id = user.user_id
    await settings_flow.put(user_id, "account", req.model_dump(mode="json", exclude_unset=True))
    prefs = await run_db("notifications.update_preferences", _account_row, user_id)

    return NotificationPreferenceResponse(
        status=ApiStatus.SUCCESS,
        message="Notification preferences updated",
        data=_prefs_resp(prefs) if prefs is not None else NotificationPreferenceResp(),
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

    data = [_team_resp(row) for row in rows]

    return NotificationTeamPreferenceListResponse(
        status=ApiStatus.SUCCESS,
        message=f"Found {len(data)} team preference override(s)",
        data=data,
    )


def _owns(user_id: int, team_id: int) -> bool:
    return Team.select().where((Team.team_id == team_id) & (Team.user_id == user_id)).exists()


def _team_row(user_id: int, team_id: int) -> Optional[NotificationTeamPreference]:
    return NotificationTeamPreference.get_or_none(
        (NotificationTeamPreference.user == user_id) & (NotificationTeamPreference.team_id == team_id)
    )


@router.put("/team-preferences/{team_id}", response_model=NotificationTeamPreferenceSingleResponse)
async def upsert_team_preference(
    team_id: int,
    req: NotificationTeamPreferenceReq,
    user: UserContext = Depends(get_db_user),
):
    """Create or update a team-level notification preference override."""
    user_id = user.user_id
    not_found = NotificationTeamPreferenceSingleResponse(
        status=ApiStatus.NOT_FOUND,
        message="Team not found",
        data=None,
    )
    if not await run_db("notifications.owns_team", _owns, user_id, team_id):
        return not_found
    await settings_flow.put(user_id, "team", req.model_dump(mode="json", exclude_unset=True), team_id)
    row = await run_db("notifications.upsert_team_preference", _team_row, user_id, team_id)
    if row is None:     # put back to the account's meanwhile
        return not_found

    return NotificationTeamPreferenceSingleResponse(
        status=ApiStatus.SUCCESS,
        message="Team preference override saved",
        data=_team_resp(row),
    )


@router.delete("/team-preferences/{team_id}")
async def delete_team_preference(
    team_id: int,
    user: UserContext = Depends(get_db_user),
):
    """Delete a team-level override, reverting that team to global defaults."""
    user_id = user.user_id
    if not await run_db("notifications.owns_team", _owns, user_id, team_id):
        return {"status": ApiStatus.NOT_FOUND.value, "message": "Team not found"}
    if await run_db("notifications.team_preference", _team_row, user_id, team_id) is None:
        return {"status": ApiStatus.NOT_FOUND.value, "message": "No override found for this team"}
    await settings_flow.put(user_id, "team_default", {}, team_id)
    return {"status": ApiStatus.SUCCESS.value, "message": "Team preference override deleted"}


# ------------------------------- push devices ------------------------------- #
# `public_key` is what a browser subscribes with, None while push is off. It is a dependency, so it is read before the
# route opens its database connection. Turning push off never waits on the notification service being up.


def _device(row: PushSubscription) -> PushDeviceResp:
    return PushDeviceResp(id=row.id, endpoint=row.endpoint, label=row.label, created_at=row.created_at,
                          last_sent_at=row.last_sent_at, failures=row.failures)


def _devices(user_id: int) -> list[PushSubscription]:
    return list(PushSubscription.select().where(PushSubscription.user == user_id).order_by(PushSubscription.id))


def _state(user_id: int, public_key: Optional[str]) -> PushStateResp:
    prefs = NotificationPreference.get_or_none(NotificationPreference.user == user_id)
    return PushStateResp(
        enabled=can_send(),
        public_key=public_key,
        delivery=(prefs.delivery if prefs is not None else None) or "email",
        devices=[_device(row) for row in _devices(user_id)],
    )


@router.get("/push", response_model=PushStateResponse)
@db_operation("notifications.push_state")
def get_push(user: UserContext = Depends(get_db_user), public_key: Optional[str] = Depends(push_key)):
    """The account's push: whether the server can send it, the key a browser subscribes with, how its
    alerts go out (Email, Push or Both) and the devices that turned push on."""
    return PushStateResponse(status=ApiStatus.SUCCESS, message="Push state", data=_state(user.user_id, public_key))


@router.post("/push/devices", response_model=PushStateResponse)
@db_operation("notifications.push_add_device")
def add_push_device(req: PushDeviceReq, user: UserContext = Depends(get_db_user),
                    public_key: Optional[str] = Depends(push_key)):
    """Turn push on in this browser: store its subscription. The endpoint is the device, so the same
    browser subscribing again replaces its row (another account's included: the browser is now this
    one's, and starts afresh). The first device of an account that never picked a delivery sets Both,
    so nothing it got by email stops; the account keeps this device and its newest others, up to
    MAX_PUSH_DEVICES."""
    if public_key is None:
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

        # Both for an account that never picked: no row reads as lineup alerts off
        # (services/moves/automation_settings.py and the GET above), so the row made here says so and turning push
        # on changes nothing but the delivery. Conditional writes, so a choice saved meanwhile stands.
        NotificationPreference.insert(
            user=user_id, lineup_alerts_enabled=False, delivery="both", created_at=now, updated_at=now,
        ).on_conflict_ignore().execute()
        NotificationPreference.update(delivery="both", updated_at=now).where(
            (NotificationPreference.user == user_id) & NotificationPreference.delivery.is_null()
        ).execute()
    return PushStateResponse(status=ApiStatus.SUCCESS, message="Push alerts on for this device",
                             data=_state(user_id, public_key))


@router.post("/push/devices/remove", response_model=PushStateResponse)
@db_operation("notifications.push_remove_device")
def remove_push_device(req: PushEndpointReq, user: UserContext = Depends(get_db_user),
                       public_key: Optional[str] = Depends(push_key_if_read)):
    """Turn push off for one of the account's devices (the browser unsubscribes itself). The delivery
    stays as chosen: Push with no device left emails."""
    PushSubscription.delete().where(
        (PushSubscription.user == user.user_id) & (PushSubscription.endpoint == req.endpoint)
    ).execute()
    return PushStateResponse(status=ApiStatus.SUCCESS, message="Push alerts off for that device",
                             data=_state(user.user_id, public_key))


def _test_targets(user_id: int, endpoint: Optional[str]) -> list[PushSubscription]:
    query = PushSubscription.select().where(PushSubscription.user == user_id)
    if endpoint is not None:
        query = query.where(PushSubscription.endpoint == endpoint)
    return list(query.order_by(PushSubscription.id))


async def _tried(user_id: int, device_id: int) -> Optional[bool]:
    """Whether the device took a test push, None where the notification service couldn't be reached for it."""
    try:
        return await try_device(user_id, device_id)
    except NotifierUnavailable:
        return None


@router.post("/push/test", response_model=PushTestResponse)
async def test_push(req: PushTestReq, user: UserContext = Depends(get_db_user),
                    public_key: Optional[str] = Depends(push_key)):
    """Send a test notification to one device (its endpoint) or every device of the account. A device
    its push service reports gone is dropped, as an alert's would be."""
    if public_key is None:
        raise BadRequestError("PUSH_OFF", "Push alerts aren't switched on for Court Vision yet")
    devices = await run_db("notifications.push_test_targets", _test_targets, user.user_id, req.endpoint)
    if not devices:
        raise NotFoundError("PUSH_NO_DEVICE", "No device has push alerts on" if req.endpoint is None
                            else "Push alerts aren't on for this device")
    took = await asyncio.gather(*(_tried(user.user_id, device.id) for device in devices))
    if all(ok is None for ok in took):
        raise NotifierUnavailable()
    rows = await run_db("notifications.push_test_rows", _devices, user.user_id)
    # One that didn't take it and whose row went with it is gone; the rest failed
    left = {row.id for row in rows}
    missed = [device.id for device, ok in zip(devices, took) if not ok]
    data = PushTestResp(
        sent=sum(1 for ok in took if ok),
        failed=sum(1 for device_id in missed if device_id in left),
        gone=sum(1 for device_id in missed if device_id not in left),
        devices=[_device(row) for row in rows],
    )
    message = (f"Sent to {data.sent} device(s)" if data.sent
               else "The push service didn't take it" if data.failed else "That device has turned push off")
    return PushTestResponse(status=ApiStatus.SUCCESS, message=message, data=data)
