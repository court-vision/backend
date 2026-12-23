"""
Integration: migration 0073 (pre-game on due events, the indirect-triggers sweep's second chunk)
against the real schema.

The data platform keeps each team's next pre-game time on the bus (pre_game.due {teams}). What
that time rests on sets the team due at once, so the route looks at it again: a team added, its
account's lineup alerts, alert minutes or daily actions level (every team of the user), and the
team's own values. A save of the same values or of a setting pre-game doesn't read is no change.
Plus the rollback.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User

pytestmark = [pytest.mark.integration]

FORWARD = (Path(MIGRATIONS_DIR) / "0073__pre_game_due_events.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0073__pre_game_due_events.rollback.sql").read_text()


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def no_events(integration_db):
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    db.execute_sql("TRUNCATE usr.notification_preferences, usr.notification_team_preferences RESTART IDENTITY CASCADE")
    yield


@pytest.fixture
def user(integration_db):
    return User.create(email="pre-game-due@courtvision.dev", clerk_user_id="user_pre_game_due", created_at=_now())


def _team(user, name):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))


def _due():
    """The unhandled pre_game.due events: (teams named, due within a minute of now)."""
    rows = db.execute_sql("SELECT keys, due_at FROM ops.events WHERE kind = 'pre_game.due' ORDER BY id").fetchall()
    now = _now()
    return [(keys.get("teams"), abs(due_at - now) < timedelta(minutes=1)) for keys, due_at in rows]


def _clear():
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")


def test_a_team_added_is_due_at_once(user):
    team = _team(user, "Minomjep")
    assert _due() == [([team.team_id], True)]


def test_the_accounts_settings_set_every_team_of_the_user_due(user):
    first, second = _team(user, "Minomjep"), _team(user, "Finest")
    _clear()
    pref = NotificationPreference.create(user=user.user_id, lineup_alerts_enabled=False)
    assert sorted(_due()) == [([first.team_id], True), ([second.team_id], True)]

    for change in ({"lineup_alerts_enabled": True}, {"alert_minutes_before": 45}, {"daily_actions_level": "act"}):
        _clear()
        NotificationPreference.update(**change).where(NotificationPreference.id == pref.id).execute()
        assert sorted(_due()) == [([first.team_id], True), ([second.team_id], True)], change

    _clear()
    pref.delete_instance()
    assert len(_due()) == 2


def test_a_save_of_the_same_values_or_another_setting_is_no_change(user):
    team = _team(user, "Minomjep")
    pref = NotificationPreference.create(user=user.user_id, alert_minutes_before=60)
    own = NotificationTeamPreference.create(user=user.user_id, team_id=team.team_id, daily_actions_level="act")
    _clear()
    NotificationPreference.update(alert_minutes_before=60, email="fan@courtvision.dev").where(
        NotificationPreference.id == pref.id).execute()
    NotificationTeamPreference.update(daily_actions_level="act", late_scratch_level="notify").where(
        NotificationTeamPreference.id == own.id).execute()
    assert _due() == []


def test_a_teams_own_values_set_only_that_team_due(user):
    team, other = _team(user, "Minomjep"), _team(user, "Finest")
    _clear()
    own = NotificationTeamPreference.create(user=user.user_id, team_id=team.team_id, lineup_alerts_enabled=True)
    assert _due() == [([team.team_id], True)]

    _clear()
    NotificationTeamPreference.update(alert_minutes_before=30).where(NotificationTeamPreference.id == own.id).execute()
    assert _due() == [([team.team_id], True)]

    _clear()
    own.delete_instance()
    assert _due() == [([team.team_id], True)]
    assert other.team_id not in {t for teams, _ in _due() for t in teams}


def test_a_team_written_twice_keeps_one_due_event(user):
    team = _team(user, "Minomjep")
    own = NotificationTeamPreference.create(user=user.user_id, team_id=team.team_id, alert_minutes_before=30)
    NotificationTeamPreference.update(alert_minutes_before=45).where(NotificationTeamPreference.id == own.id).execute()
    assert _due() == [([team.team_id], True)]


def test_the_rollback_drops_the_triggers_and_the_forward_file_runs_again(user):
    try:
        db.execute_sql(ROLLBACK)
        _team(user, "Minomjep")
        assert _due() == []
    finally:
        db.execute_sql(FORWARD)
    # The forward file asks for one look at every team
    assert _due() == [(None, True)]
    team = _team(user, "Finest")
    assert _due() == [(None, True), ([team.team_id], True)]
