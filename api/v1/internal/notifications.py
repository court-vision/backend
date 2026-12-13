"""
Notification API Routes

Endpoints for managing notification preferences.
Uses Clerk authentication (same as teams, matchups, etc.).
"""

from fastapi import APIRouter, Depends

from api.deps import UserContext, get_db_user
from db.base import db_operation
from db.models.teams import Team
from db.models.notifications import NotificationPreference, NotificationTeamPreference
from schemas.common import ApiStatus
from schemas.notifications import (
    NotificationPreferenceReq,
    NotificationPreferenceResp,
    NotificationPreferenceResponse,
    NotificationTeamPreferenceReq,
    NotificationTeamPreferenceResp,
    NotificationTeamPreferenceListResponse,
    NotificationTeamPreferenceSingleResponse,
)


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
