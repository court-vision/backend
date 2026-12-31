"""
What a team's automations are set to (services/moves/automation_settings.py): the team's own row, field by field, over its
account's.
"""

from types import SimpleNamespace

import pytest

from services.moves import automation_settings
from services.moves.automation_settings import AutomationSettings

pytestmark = [pytest.mark.unit]


def account(**fields):
    return SimpleNamespace(**dict(dict(lineup_alerts_enabled=True, auto_lineup_enabled=False, alert_minutes_before=90,
                                       late_scratch_level="off", daily_actions_level="off"), **fields))


def own(**fields):
    return SimpleNamespace(**dict(dict.fromkeys(("lineup_alerts_enabled", "auto_lineup_enabled", "alert_minutes_before",
                                                 "late_scratch_level", "daily_actions_level")), **fields))


def test_nothing_saved_anywhere_runs_nothing():
    assert automation_settings.of(None, None) == AutomationSettings(False, False, 90, "off", "off")


def test_a_field_the_team_left_empty_follows_the_account():
    prefs = account(auto_lineup_enabled=True, alert_minutes_before=60, late_scratch_level="notify", daily_actions_level="act")
    assert automation_settings.of(prefs, None) == automation_settings.of(prefs, own()) == \
        AutomationSettings(True, True, 60, "notify", "act")
    assert automation_settings.of(prefs, own(auto_lineup_enabled=False, late_scratch_level="act")) == \
        AutomationSettings(True, False, 60, "act", "act")
    assert automation_settings.of(prefs, own(late_scratch_level="off", daily_actions_level="off")) == \
        AutomationSettings(True, True, 60, "off", "off")


def test_a_teams_own_alerts_run_while_the_accounts_are_off():
    off = account(lineup_alerts_enabled=False, auto_lineup_enabled=True)
    assert automation_settings.of(off, None) == AutomationSettings(False, False, 90)     # no alerts, so no auto-lineup
    assert automation_settings.of(off, own(lineup_alerts_enabled=True)) == AutomationSettings(True, True, 90)
    assert automation_settings.of(None, own(lineup_alerts_enabled=True)) == AutomationSettings(True, False, 90)
    assert not automation_settings.of(account(auto_lineup_enabled=True), own(lineup_alerts_enabled=False)).auto_lineup


def test_a_level_nobody_built_is_passed_over():
    assert automation_settings.of(account(daily_actions_level="notify"), None).daily_actions == "off"
    assert automation_settings.of(account(daily_actions_level="act"), own(daily_actions_level="notify")).daily_actions == "act"


def test_a_times_words_are_the_alerts_the_minutes_and_daily_actions():
    """What a save must change for its teams to be looked at: auto-lineup changes what a look does, not when."""
    on = automation_settings.of(account(), None)
    assert on.before_tip == automation_settings.of(account(auto_lineup_enabled=True, late_scratch_level="act"), None).before_tip
    for change in (dict(lineup_alerts_enabled=False), dict(alert_minutes_before=60), dict(daily_actions_level="act")):
        assert automation_settings.of(account(**change), None).before_tip != on.before_tip
