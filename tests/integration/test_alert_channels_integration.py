"""
Integration: a channel per kind of alert (migration 0076) against the real schema.

The preferences routes keep the account's picks and each team's (sent picks replace them, left out
they stay, none stored as NULL); a pick the API doesn't know is refused. Then NotificationService
sending one alert per kind the way its owner picked on its team: the team's pick, else the
account's, else the account's delivery; Off sends nothing. A preferences row inserted without the
three retired lineup-check toggles still goes in. Only the push service and the email are faked.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cv_core import notifications as sender
from cv_core.web_push import PushOutcome, generate_vapid_keys
from pydantic import SecretStr, ValidationError

from api.v1.internal import notifications as route
from core.settings import settings
from db.base import db
from db.migrate import MIGRATIONS_DIR
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference, PushSubscription
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.notifications import NotificationPreferenceReq, NotificationTeamPreferenceReq
from cv_core.notifications import NotificationResult
from services.notification_service import NotificationService

pytestmark = [pytest.mark.integration]

PRIVATE, _ = generate_vapid_keys()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0076__alert_channels.rollback.sql").read_text()
FORWARD = (Path(MIGRATIONS_DIR) / "0076__alert_channels.sql").read_text()


def _user(n: int) -> SimpleNamespace:
    row = User.create(email=f"channels{n}@courtvision.dev", clerk_user_id=f"user_channels_{n}",
                      created_at=datetime.now(timezone.utc).replace(tzinfo=None))
    return SimpleNamespace(user_id=row.user_id, email=row.email)


def _team(user, name: str) -> Team:
    info = {"provider": "espn", "league_id": 4321, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"4321{name}", league_info=json.dumps(info))


def put(user, **fields):
    return asyncio.run(route.update_preferences(NotificationPreferenceReq(**fields), user)).data


def put_team(user, team, **fields):
    return asyncio.run(route.upsert_team_preference(team.team_id, NotificationTeamPreferenceReq(**fields), user)).data


def stored(user, team=None):
    if team is None:
        return NotificationPreference.get(NotificationPreference.user == user.user_id).channels
    return NotificationTeamPreference.get((NotificationTeamPreference.user == user.user_id)
                                          & (NotificationTeamPreference.team_id == team.team_id)).channels


@pytest.fixture
def sent(integration_db, monkeypatch):
    """Every push posted and email sent, with a key and the push service taking each push."""
    monkeypatch.setattr(settings, "vapid_private_key", SecretStr(PRIVATE))
    out = SimpleNamespace(pushes=[], emails=[])

    def push(ep, p256dh, auth, payload, *, private_key, subject, **kw):
        out.pushes.append((ep, payload["kind"]))
        return PushOutcome(ok=True, status=201)

    def email(self, to, subject, body):
        out.emails.append(subject)
        return NotificationResult(success=True, message_id="m1")

    monkeypatch.setattr(sender, "send_push", push)
    monkeypatch.setattr(NotificationService, "_send_email", email)
    return out


# ---- the routes ----


def test_the_account_picks_round_trip_and_stay_when_left_out(integration_db):
    user = _user(1)
    data = put(user, channels={"late_scratch": "push", "lineup_alert": "off"})
    # In the table's order, whatever order they were sent in
    assert list(data.channels.items()) == [("lineup_alert", "off"), ("late_scratch", "push")]
    assert stored(user) == {"lineup_alert": "off", "late_scratch": "push"}
    # A save from the other sheet (no channels) keeps them
    assert put(user, lineup_alerts_enabled=False).channels == {"lineup_alert": "off", "late_scratch": "push"}
    assert route.get_preferences.__wrapped__(user).data.channels == {"lineup_alert": "off", "late_scratch": "push"}
    # {} clears every pick: every alert goes by the delivery again
    assert put(user, channels={}, delivery="both").channels == {}
    assert stored(user) is None


def test_a_channels_save_keeps_every_other_setting(integration_db):
    user = _user(1)
    put(user, lineup_alerts_enabled=False, alert_minutes_before=60, auto_lineup_enabled=True,
        late_scratch_level="act", email="wemby@courtvision.dev", delivery="push")
    data = put(user, channels={"late_scratch": "push"})
    assert (data.lineup_alerts_enabled, data.alert_minutes_before, data.auto_lineup_enabled) == (False, 60, True)
    assert (data.late_scratch_level, data.email, data.delivery) == ("act", "wemby@courtvision.dev", "push")
    assert data.channels == {"late_scratch": "push"}
    # A null level or delivery keeps the stored one; a null email clears the address
    data = put(user, late_scratch_level=None, delivery=None, email=None)
    assert (data.late_scratch_level, data.delivery, data.email) == ("act", "push", None)


def test_a_save_without_channels_never_writes_back_older_picks(integration_db, monkeypatch):
    # Two requests at once: one loads the row, the other saves Off, then the first saves another
    # setting. Only the columns the first one sent are written, so Off stays.
    user = _user(1)
    team = _team(user, "Wemby's Team")
    put(user, channels={"late_scratch": "push"})
    put_team(user, team, channels={"late_scratch": "push"}, alert_minutes_before=60)
    stale = NotificationPreference.get(NotificationPreference.user == user.user_id)
    stale_team = NotificationTeamPreference.get(NotificationTeamPreference.team_id == team.team_id)
    put(user, channels={"late_scratch": "off"})
    put_team(user, team, channels={"late_scratch": "off"})
    real_select = NotificationPreference.select
    monkeypatch.setattr(NotificationPreference, "select", classmethod(lambda cls, *a: _Rows(stale, real_select())))
    real_team_select = NotificationTeamPreference.select
    monkeypatch.setattr(NotificationTeamPreference, "select",
                        classmethod(lambda cls, *a: _Rows(stale_team, real_team_select())))
    put(user, alert_minutes_before=45)
    put_team(user, team, alert_minutes_before=45)
    monkeypatch.undo()
    assert stored(user) == {"late_scratch": "off"} and stored(user, team) == {"late_scratch": "off"}
    assert NotificationPreference.get(NotificationPreference.user == user.user_id).alert_minutes_before == 45


class _Rows:
    """A select that hands back a row loaded earlier (the other request's view)."""

    def __init__(self, row, query):
        self.row, self.query = row, query

    def where(self, *a):
        return self

    def get(self, *a):
        return self.row


def test_an_account_without_a_row_has_no_picks(integration_db):
    assert route.get_preferences.__wrapped__(_user(1)).data.channels == {}


def test_a_team_pick_replaces_the_teams_and_null_clears_it(integration_db):
    user = _user(1)
    team = _team(user, "Wemby's Team")
    data = put_team(user, team, channels={"stream_lane": "both"}, alert_minutes_before=60)
    assert data.channels == {"stream_lane": "both"} and data.alert_minutes_before == 60
    assert put_team(user, team, channels={"late_scratch": "off"}).channels == {"late_scratch": "off"}
    # Another field alone leaves the picks as they are
    assert put_team(user, team, alert_minutes_before=90).channels == {"late_scratch": "off"}
    data = put_team(user, team, channels=None)
    assert data.channels is None and data.alert_minutes_before == 90 and stored(user, team) is None
    assert put_team(user, team, channels={}).channels is None
    listed = route.get_team_preferences.__wrapped__(user).data
    assert [(t.team_id, t.channels) for t in listed] == [(team.team_id, None)]


def test_an_unknown_kind_or_channel_is_refused():
    with pytest.raises(ValidationError):
        NotificationPreferenceReq(channels={"late_scratches": "push"})
    with pytest.raises(ValidationError):
        NotificationTeamPreferenceReq(channels={"late_scratch": "sms"})


def test_a_row_without_the_retired_toggles_goes_in(integration_db):
    user = _user(1)
    NotificationPreference.create(user=user.user_id)
    row = db.execute_sql(
        "SELECT alert_benched_starters, alert_active_non_playing, alert_injured_active, channels"
        " FROM usr.notification_preferences WHERE user_id = %s", (user.user_id,)).fetchone()
    assert row == (True, True, True, None)


def test_the_column_refuses_anything_but_an_object(integration_db):
    user = _user(1)
    NotificationPreference.create(user=user.user_id)
    with pytest.raises(Exception):
        with db.atomic():
            db.execute_sql("UPDATE usr.notification_preferences SET channels = '[\"push\"]'::jsonb WHERE user_id = %s",
                           (user.user_id,))


def test_rollback_keeps_the_picks_and_forward_again_changes_nothing(integration_db):
    user = _user(1)
    put(user, channels={"late_scratch": "push"})
    db.execute_sql(ROLLBACK)
    # Code from before 0076 never names the column, so it stays, picks and all
    assert stored(user) == {"late_scratch": "push"}
    db.execute_sql(FORWARD)
    assert stored(user) == {"late_scratch": "push"}


# ---- sending ----


def test_each_alert_goes_by_its_teams_pick_else_the_accounts_else_the_delivery(sent):
    user = _user(1)
    mine, other = _team(user, "Wemby's Team"), _team(user, "Spare Team")
    put(user, delivery="email", channels={"late_scratch": "push", "auto_lineup": "off"})
    put_team(user, mine, channels={"late_scratch": "off", "auto_lineup": "both"})
    PushSubscription.create(user=user.user_id, endpoint="https://web.push.apple.com/x", p256dh="k", auth="a")
    service = NotificationService()
    owner = User.get_by_id(user.user_id)
    late = {"outcome": "applied", "player_name": "Victor Wembanyama", "verdict": "out",
            "moves": [{"player_id": 1, "name": "Victor Wembanyama", "role": "bench", "note": "OUT"}]}

    # The team's own: late scratches off, the auto-lineup summary both ways
    assert service.send_late_scratch_result(owner, mine, late).muted
    service.send_auto_lineup_summary(owner, mine, [], [], "7:30 PM")
    assert sent.pushes == [("https://web.push.apple.com/x", "auto_lineup")] and len(sent.emails) == 1

    # The other team takes the account's picks: late scratches push, the summary off
    sent.pushes.clear(), sent.emails.clear()
    service.send_late_scratch_result(owner, other, late)
    assert service.send_auto_lineup_summary(owner, other, [], [], "7:30 PM").muted
    assert sent.pushes == [("https://web.push.apple.com/x", "late_scratch")] and sent.emails == []

    # A kind nobody picked goes by the delivery
    sent.pushes.clear()
    result = service.send_message(user.email, "Dime paused itself on Spare Team", "Dime stopped.",
                                  user_id=user.user_id, team_id=other.team_id)
    assert result.success and not result.muted and sent.pushes == [] and len(sent.emails) == 1
