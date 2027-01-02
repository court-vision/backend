"""
Integration: a save of settings as a step (services/steps/settings_flow.py) against the real schema: the account's,
one team's, back to the account's, and Dime's levels. What each stores is what its route stored before; the
times that follow are named exactly when something a time rests on changed, a step that runs again
gives the answer it gave and stores nothing over what was saved since.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from api.v1.internal import notifications as route
from cv_core.errors import AppError
from core.settings import settings
from db.base import db
from db.models.autopilot import Autopilot
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import SaveSettings, TakeSettings
from schemas.notifications import NotificationPreferenceReq, NotificationTeamPreferenceReq
from services.clients import flows_client
from services.steps import settings_flow
from services.dime import checkins
from services.moves import levels

pytestmark = [pytest.mark.integration]


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh(integration_db):
    db.execute_sql("TRUNCATE usr.notification_preferences, usr.notification_team_preferences,"
                   " usr.autopilot RESTART IDENTITY CASCADE")
    yield


def _user(n):
    return User.create(email=f"saves{n}@courtvision.dev", clerk_user_id=f"user_saves_{n}", created_at=_now())


@pytest.fixture
def me(integration_db):
    return _user(1)


def _team(user, name="Minomjep"):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))


def req(kind, values=None, team=None, ago=timedelta()):
    return TakeSettings(kind=kind, team_id=team.team_id if team is not None else None, values=values or {}, asked_at=_now() - ago)


def step(user, sent):
    """The step's answer, and whose times follow from it."""
    got = run(settings_flow.write_step(user.user_id, sent))
    return got, {(t.object, t.key) for t in got.timed}


def looks_at(*teams):
    return {("Team", str(team.team_id)) for team in teams}


def test_the_account_s_settings_and_when_its_teams_have_to_be_looked_at(me):
    follows, own = _team(me), _team(me, "Its own")
    _team(_user(2), "Not theirs")
    NotificationTeamPreference.create(user=me.user_id, team_id=own.team_id, lineup_alerts_enabled=True,
                                      alert_minutes_before=20, daily_actions_level="off")
    first = req("account", {"lineup_alerts_enabled": True, "alert_minutes_before": 45, "email": "fan@courtvision.dev"})
    got, timed = step(me, first)
    row = NotificationPreference.get(NotificationPreference.user == me.user_id)
    assert (row.lineup_alerts_enabled, row.alert_minutes_before, row.email, row.late_scratch_level, row.delivery) == (
        True, 45, "fan@courtvision.dev", "off", None)
    # The team with values of its own keeps the times it had
    assert got.outcome == "saved" and timed == looks_at(follows)
    assert abs(got.timed[0].due_at - _now()) < timedelta(seconds=30)

    # Its answer was lost and the step runs again: nothing differs any more, and it still names the team
    assert step(me, first)[0] == got

    # Saved again seconds later, one that changes no time has nobody looked at
    for values, looks in (({"alert_minutes_before": 45, "email": None}, False), ({"late_scratch_level": "act"}, False),
                          ({"channels": {"lineup_alert": "off"}}, False), ({"alert_minutes_before": 30}, True),
                          ({"daily_actions_level": "act"}, True), ({"daily_actions_level": None}, False), ({}, False)):
        got, timed = step(me, req("account", values))
        assert got.outcome == "saved" and timed == (looks_at(follows) if looks else set()), values
    row = NotificationPreference.get(NotificationPreference.user == me.user_id)
    assert (row.alert_minutes_before, row.email, row.late_scratch_level, row.daily_actions_level) == (30, None, "act", "act")
    assert row.channels == {"lineup_alert": "off"}


def test_a_first_save_that_switches_nothing_on_times_nothing(me):
    """No team has a time from such a row, as with none."""
    _team(me)
    got, timed = step(me, req("account", {"lineup_alerts_enabled": False, "late_scratch_level": "notify"}))
    assert got.outcome == "saved" and timed == set()


def test_a_team_s_own_values_and_back_to_the_account_s(me):
    team = _team(me)
    got, timed = step(me, req("team", {"lineup_alerts_enabled": True, "alert_minutes_before": 20}, team))
    assert got.outcome == "saved" and timed == looks_at(team)
    assert step(me, req("team", {"late_scratch_level": "notify", "email": "own@courtvision.dev"}, team))[1] == set()
    assert step(me, req("team", {"alert_minutes_before": None}, team))[1] == looks_at(team)
    row = NotificationTeamPreference.get(NotificationTeamPreference.team_id == team.team_id)
    assert (row.lineup_alerts_enabled, row.alert_minutes_before, row.late_scratch_level, row.email) == (
        True, None, "notify", "own@courtvision.dev")

    back = req("team_default", {}, team)
    assert step(me, back)[1] == looks_at(team) and NotificationTeamPreference.select().count() == 0
    assert step(me, back)[1] == looks_at(team)                 # run again: it had taken the row, and says the same
    assert step(me, req("team_default", {}, team))[1] == set()     # another, with nothing left to take
    NotificationTeamPreference.create(user=me.user_id, team_id=team.team_id, late_scratch_level="act")
    assert step(me, req("team_default", {}, team))[1] == set()     # a row that held no time
    assert NotificationTeamPreference.select().count() == 0


def test_a_team_that_is_not_the_user_s_is_refused(me):
    theirs = _team(_user(2))
    for kind, values in (("team", {"lineup_alerts_enabled": True}), ("team_default", {}), ("dime", {"checkins": True})):
        got = run(settings_flow.write_step(me.user_id, req(kind, values, theirs)))
        assert (got.outcome, got.error.status_code, got.error.error_code) == ("refused", 404, "TEAM_NOT_FOUND")
    assert NotificationTeamPreference.select().count() == 0 and Autopilot.select().count() == 0


def test_dime_s_levels_time_the_team_and_so_does_what_the_switch_does_to_the_lineup(me):
    team = _team(me)
    key = ("Team", str(team.team_id))
    on = req("dime", {"checkins": True, "autopilot": None, "levels": {}}, team)
    got, timed = step(me, on)
    row = Autopilot.get(Autopilot.team_id == team.team_id)
    assert row.paused_at is None and timed == {key}
    assert abs(got.timed[0].due_at - _now()) < timedelta(seconds=30)
    assert step(me, on)[1] == {key}                            # run again: it is on already, and still due

    # On and looked at since: a level that changes no time names the one it has, which its object holds
    later = _now() + timedelta(hours=5)
    Autopilot.update(next_checkin_at=later).where(Autopilot.team_id == team.team_id).execute()
    got, timed = step(me, req("dime", {"levels": {"lanes": "ai"}}, team))
    assert timed == {key} and got.timed[0].due_at == later

    # The switch turns the lineup alert on, so the team has a time before the tip that it didn't have
    got, timed = step(me, req("dime", {"autopilot": True, "levels": {}}, team))
    assert timed == {key} and got.timed[0].due_at <= _now()

    # Off: the team is looked at once more, which clears its time
    got, timed = step(me, req("dime", {"checkins": False, "levels": {}}, team))
    assert key in timed and next(t for t in got.timed if t.object == "Team").due_at <= _now()
    Autopilot.update(next_checkin_at=None).where(Autopilot.team_id == team.team_id).execute()
    assert key not in step(me, req("dime", {"levels": {"lanes": "act"}}, team))[1]


def test_a_save_as_it_was_sent_before_is_stored_once_and_not_too_late(me):
    """What may be on its way while this is deployed (settings_flow.save_step)."""
    def sent(wait):
        return SaveSettings(kind="account", values={"alert_minutes_before": 45}, good_until=_now() + timedelta(seconds=wait))
    assert run(settings_flow.save_step(me.user_id, sent(-1))).outcome == "late" and NotificationPreference.select().count() == 0
    once = sent(13)
    assert run(settings_flow.save_step(me.user_id, once)).outcome == "saved"
    step(me, req("account", {"alert_minutes_before": 60}))
    assert run(settings_flow.save_step(me.user_id, once)).outcome == "saved"
    assert NotificationPreference.get(NotificationPreference.user == me.user_id).alert_minutes_before == 60


def _team_row(team):
    return NotificationTeamPreference.get_or_none(NotificationTeamPreference.team_id == team.team_id)


def _paused(team):
    return Autopilot.get(Autopilot.team_id == team.team_id).paused_at is not None


@pytest.mark.parametrize("kind, first, second, holds", [
    ("account", {"alert_minutes_before": 45}, {"alert_minutes_before": 60},
     lambda me, team: NotificationPreference.get(NotificationPreference.user == me.user_id).alert_minutes_before == 60),
    ("team", {"channels": {"late_scratch": "push"}}, {"channels": {"late_scratch": "off"}},
     lambda me, team: _team_row(team).channels == {"late_scratch": "off"}),
    ("team_default", {}, None, lambda me, team: _team_row(team).alert_minutes_before == 25),
    ("dime", {"autopilot": True, "levels": {}}, {"checkins": False, "levels": {}}, lambda me, team: _paused(team)),
])
def test_a_save_that_comes_again_never_undoes_a_later_one(me, monkeypatch, kind, first, second, holds):
    """Restate has it and the flows are down, so `put` stores it. Then the user saves again, and then the flow brings the first."""
    team, sent = _team(me), []
    own = team if kind != "account" else None
    if kind == "team_default":
        NotificationTeamPreference.create(user=me.user_id, team_id=team.team_id, lineup_alerts_enabled=True)

    async def hand_over(command, key, message, *, idempotency_key, step):
        sent.append(message)
        return flows_client.HandedOver(None)
    monkeypatch.setattr(flows_client, "hand_over", hand_over)
    run(settings_flow.put(me.user_id, kind, first, own.team_id if own is not None else None))
    # Another of its kind, or for a reset, values of the team's own again
    step(me, req(kind, second, own) if second is not None else req("team", {"alert_minutes_before": 25}, team))
    timed = step(me, _passed_on(sent[0]))[1]
    assert holds(me, team)
    assert timed == (looks_at(team) if kind != "team" else set())       # what the first had named: nobody else told them


def test_a_save_that_was_never_in_force_stays_out_once_the_user_has_saved_again(me):
    """Restate had the first, and the backend went down before it stored it: its user saw an error, and saved another."""
    left = req("account", {"alert_minutes_before": 45}, ago=timedelta(seconds=3))
    step(me, req("account", {"alert_minutes_before": 60}))
    got, timed = step(me, _passed_on(left))
    assert (got.outcome, got.error.error_code, timed) == ("refused", "SETTINGS_SAVED_SINCE", set())
    assert NotificationPreference.get(NotificationPreference.user == me.user_id).alert_minutes_before == 60
    # Two at once may come in the other order, and with nothing saved since the late one is what the user wants
    assert step(me, req("account", {"lineup_alerts_enabled": False}, ago=timedelta(seconds=1)))[0].outcome == "saved"
    other = _user(3)
    assert step(other, left)[0].outcome == "saved"


def _passed_on(sent):
    """The command as the step brings it: through JSON, and Go's times, which drop the zeros at the end."""
    body = json.loads(sent.model_dump_json())
    at = datetime.fromisoformat(body["asked_at"])
    body["asked_at"] = at.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".") + "Z"
    return TakeSettings.model_validate_json(json.dumps(body))


def test_a_user_s_next_save_drops_the_answers_nobody_can_ask_for_any_more(me):
    other = _user(2)
    step(me, req("account", {"lineup_alerts_enabled": True}))
    step(other, req("account", {}))
    db.execute_sql("UPDATE usr.settings_saves SET saved_at = now() - interval '169 hours'")
    step(me, req("account", {"alert_minutes_before": 30}))
    kept = db.execute_sql("SELECT user_id, count(*) FROM usr.settings_saves GROUP BY 1 ORDER BY 1").fetchall()
    assert [tuple(k) for k in kept] == [(me.user_id, 1), (other.user_id, 1)]


# ---- the routes --------------------------------------------------------------------------------


def test_the_routes_answer_from_the_rows_the_step_wrote(me):
    team, user = _team(me), SimpleNamespace(user_id=me.user_id)
    put = run(route.update_preferences(NotificationPreferenceReq(alert_minutes_before=45, delivery="push"), user))
    assert put.status == "success" and (put.data.alert_minutes_before, put.data.delivery) == (45, "push")
    own = run(route.upsert_team_preference(team.team_id, NotificationTeamPreferenceReq(
        channels={"late_scratch": "push"}), user))
    assert own.data.has_override and own.data.channels == {"late_scratch": "push"} and own.data.alert_minutes_before is None
    assert run(route.upsert_team_preference(999_999, NotificationTeamPreferenceReq(), user)).status == "not_found"
    assert run(route.delete_team_preference(team.team_id, user))["status"] == "success"
    gone = run(route.delete_team_preference(team.team_id, user))
    assert gone == {"status": "not_found", "message": "No override found for this team"}
    assert run(route.delete_team_preference(999_999, user))["message"] == "Team not found"


def test_nothing_is_saved_when_restate_is_out_of_reach(me, monkeypatch):
    team, user, tried = _team(me), SimpleNamespace(user_id=me.user_id), []

    async def hand_over(command, key, message, *, idempotency_key, step):
        tried.append(message.kind)
        raise flows_client._untaken()
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    monkeypatch.setattr(settings, "ai_agent_user_ids", [me.user_id])
    monkeypatch.setattr(flows_client, "hand_over", hand_over)
    with pytest.raises(flows_client.FlowsUnavailable):
        run(route.update_preferences(NotificationPreferenceReq(lineup_alerts_enabled=True), user))
    with pytest.raises(flows_client.FlowsUnavailable):
        run(checkins.set_autopilot(me.user_id, team.team_id, levels.Change(checkins=True)))
    with pytest.raises(AppError):
        run(checkins.set_autopilot(me.user_id, team.team_id, levels.Change()))      # nothing to change: never sent
    assert tried == ["account", "dime"]
    assert NotificationPreference.select().count() == 0 and Autopilot.select().count() == 0
