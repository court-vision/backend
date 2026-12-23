"""
Integration: a save of settings as a step (services/settings_flow.py) against the real schema: the account's,
one team's, back to the account's, and Dime's levels. What each stores is what its route stored before; the
times that follow are named exactly when migration 0073's triggers put them on the bus, a step that runs again
gives the answer it gave and stores nothing over what was saved since, and one that comes too late writes nothing.
"""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from api.v1.internal import notifications as route
from cv_core.errors import AppError
from core.settings import settings
from db.base import db, run_db
from db.models.autopilot import Autopilot
from cv_core.db.models.notifications import NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import SaveSettings
from schemas.notifications import NotificationPreferenceReq, NotificationTeamPreferenceReq
from services import flows_client, settings_flow
from services.ai import checkins, levels

pytestmark = [pytest.mark.integration]


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def fresh(integration_db):
    db.execute_sql("TRUNCATE usr.notification_preferences, usr.notification_team_preferences,"
                   " usr.autopilot RESTART IDENTITY CASCADE")
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    yield


def _user(n):
    return User.create(email=f"saves{n}@courtvision.dev", clerk_user_id=f"user_saves_{n}", created_at=_now())


@pytest.fixture
def me(integration_db):
    return _user(1)


def _team(user, name="Minomjep"):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    team = Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    return team


def req(kind, values=None, team=None, wait=13.0):
    return SaveSettings(kind=kind, team_id=team.team_id if team is not None else None, values=values or {},
                        good_until=_now() + timedelta(seconds=wait))


def step(user, sent):
    """The step's answer: what follows from it, and what the triggers put on the bus meanwhile."""
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    got = run(settings_flow.save_step(user.user_id, sent))
    on_bus = {k for (k,) in db.execute_sql("SELECT DISTINCT kind FROM ops.events").fetchall()}
    return got, {(t.object, t.key) for t in got.timed}, on_bus


PRE_GAME = {("Calendar", "pre-game")}


def test_the_account_s_settings_and_when_pre_game_has_to_look(me):
    _team(me)
    first = req("account", {"lineup_alerts_enabled": True, "alert_minutes_before": 45, "email": "fan@courtvision.dev"})
    got, timed, bus = step(me, first)
    row = NotificationPreference.get(NotificationPreference.user == me.user_id)
    assert (row.lineup_alerts_enabled, row.alert_minutes_before, row.email, row.late_scratch_level, row.delivery) == (
        True, 45, "fan@courtvision.dev", "off", None)
    assert got.outcome == "saved" and timed == PRE_GAME and bus == {"pre_game.due"}
    assert abs(got.timed[0].due_at - _now()) < timedelta(seconds=30)

    # Its answer was lost and the step runs again: nothing differs any more, and it still says pre-game has to look
    assert step(me, first)[0] == got

    # Saved again seconds later, one that changes nothing pre-game reads has it look for nothing
    for values, looks in (({"alert_minutes_before": 45, "email": None}, False), ({"late_scratch_level": "act"}, False),
                          ({"channels": {"lineup_alert": "off"}}, False), ({"alert_minutes_before": 30}, True),
                          ({"daily_actions_level": "act"}, True), ({"daily_actions_level": None}, False), ({}, False)):
        got, timed, bus = step(me, req("account", values))
        assert got.outcome == "saved" and (timed == PRE_GAME) is looks is (bus == {"pre_game.due"}), values
    row = NotificationPreference.get(NotificationPreference.user == me.user_id)
    assert (row.alert_minutes_before, row.email, row.late_scratch_level, row.daily_actions_level) == (30, None, "act", "act")
    assert row.channels == {"lineup_alert": "off"}


def test_a_first_save_that_switches_nothing_on_times_nothing(me):
    """The bus woke pre-game for any first row; what it reads is the same as with none."""
    _team(me)
    got, timed, _ = step(me, req("account", {"lineup_alerts_enabled": False, "late_scratch_level": "notify"}))
    assert got.outcome == "saved" and timed == set()


def test_a_team_s_own_values_and_back_to_the_account_s(me):
    team = _team(me)
    got, timed, bus = step(me, req("team", {"lineup_alerts_enabled": True, "alert_minutes_before": 20}, team))
    assert got.outcome == "saved" and timed == PRE_GAME and bus == {"pre_game.due"}
    assert step(me, req("team", {"late_scratch_level": "notify", "email": "own@courtvision.dev"}, team))[1:] == (set(), set())
    assert step(me, req("team", {"alert_minutes_before": None}, team))[1:] == (PRE_GAME, {"pre_game.due"})
    row = NotificationTeamPreference.get(NotificationTeamPreference.team_id == team.team_id)
    assert (row.lineup_alerts_enabled, row.alert_minutes_before, row.late_scratch_level, row.email) == (
        True, None, "notify", "own@courtvision.dev")

    back = req("team_default", {}, team)
    assert step(me, back)[1:] == (PRE_GAME, {"pre_game.due"}) and NotificationTeamPreference.select().count() == 0
    assert step(me, back)[1] == PRE_GAME                       # run again: it had taken the row, and says the same
    assert step(me, req("team_default", {}, team))[1] == set()     # another, with nothing left to take
    NotificationTeamPreference.create(user=me.user_id, team_id=team.team_id, late_scratch_level="act")
    assert step(me, req("team_default", {}, team))[1] == set()     # a row that held nothing pre-game reads
    assert NotificationTeamPreference.select().count() == 0


def test_a_team_that_is_not_the_user_s_is_refused(me):
    theirs = _team(_user(2))
    for kind, values in (("team", {"lineup_alerts_enabled": True}), ("team_default", {}), ("dime", {"checkins": True})):
        got = run(settings_flow.save_step(me.user_id, req(kind, values, theirs)))
        assert (got.outcome, got.error.status_code, got.error.error_code) == ("refused", 404, "TEAM_NOT_FOUND")
    assert NotificationTeamPreference.select().count() == 0 and Autopilot.select().count() == 0


def test_dime_s_levels_time_the_team_and_what_the_switch_does_to_the_lineup_times_pre_game(me):
    team = _team(me)
    key = ("Team", str(team.team_id))
    on = req("dime", {"checkins": True, "autopilot": None, "levels": {}}, team)
    got, timed, bus = step(me, on)
    row = Autopilot.get(Autopilot.team_id == team.team_id)
    assert row.paused_at is None and timed == {key} and "checkin.due" in bus
    assert abs(got.timed[0].due_at - _now()) < timedelta(seconds=30)
    assert step(me, on)[1] == {key}                            # run again: it is on already, and still due

    # On and looked at since: a level that changes no time names the one it has, which its object holds
    later = _now() + timedelta(hours=5)
    Autopilot.update(next_checkin_at=later).where(Autopilot.team_id == team.team_id).execute()
    got, timed, _ = step(me, req("dime", {"levels": {"lanes": "ai"}}, team))
    assert timed == {key} and got.timed[0].due_at == later

    # The switch puts the lineup at Act, which pre-game's daily actions rest on
    got, timed, bus = step(me, req("dime", {"autopilot": True, "levels": {}}, team))
    assert timed == {key} | PRE_GAME and "pre_game.due" in bus

    # Off: the team is looked at once more, which clears its time
    got, timed, _ = step(me, req("dime", {"checkins": False, "levels": {}}, team))
    assert key in timed and next(t for t in got.timed if t.object == "Team").due_at <= _now()
    Autopilot.update(next_checkin_at=None).where(Autopilot.team_id == team.team_id).execute()
    assert key not in step(me, req("dime", {"levels": {"lanes": "act"}}, team))[1]


def test_a_step_that_comes_too_late_writes_nothing(me):
    team = _team(me)
    for sent in (req("account", {"lineup_alerts_enabled": True}, wait=-1),
                 req("team", {"lineup_alerts_enabled": True}, team, wait=-1),
                 req("dime", {"checkins": True, "levels": {}}, team, wait=-1)):
        assert step(me, sent)[0].outcome == "late"
    assert (NotificationPreference.select().count(), NotificationTeamPreference.select().count(),
            Autopilot.select().count()) == (0, 0, 0)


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
def test_a_save_whose_answer_was_lost_never_undoes_a_later_one(me, monkeypatch, kind, first, second, holds):
    """It was stored, its answer never came, and the user saved again meanwhile: the write its caller falls
    back on finds that it was done."""
    team, told = _team(me), []
    own = team if kind != "account" else None
    if kind == "team_default":
        NotificationTeamPreference.create(user=me.user_id, team_id=team.team_id, lineup_alerts_enabled=True)

    async def call(command, key, sent, *, idempotency_key):
        told.append(("stored", await run_db("test.step", settings_flow.write, me.user_id, _passed_on(sent), sent.good_until)))
        # The later save: another of its kind, or for a reset, values of the team's own again
        later = req(kind, second, own) if second is not None else req("team", {"alert_minutes_before": 25}, team)
        await run_db("test.later", settings_flow.write, me.user_id, later)
        raise flows_client.FlowsUnavailable()

    async def send(command, key, message, *, idempotency_key):
        told.append((command.object, key))
        return True

    async def waited(until):
        pass
    monkeypatch.setattr(settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(flows_client, "send", send)
    monkeypatch.setattr(flows_client, "wait_out", waited)
    run(settings_flow.put(me.user_id, kind, first, own.team_id if own is not None else None))
    assert holds(me, team)
    # What it had named is told again, since the flow that would have told them may not have
    (_, stored), *looks = told
    assert looks == [(t.object, t.key) for t in stored.timed if t.due_at <= _now()]


def _passed_on(sent):
    """The command as the step brings it: through JSON, and Go's times, which drop the zeros at the end."""
    body = json.loads(sent.model_dump_json())
    at = datetime.fromisoformat(body["good_until"])
    body["good_until"] = at.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".") + "Z"
    return SaveSettings.model_validate_json(json.dumps(body))


def test_a_done_save_asked_for_again_past_its_time_says_what_it_did(me):
    sent = req("account", {"lineup_alerts_enabled": True}, wait=0.3)
    got = step(me, sent)[0]
    time.sleep(0.4)
    assert got.outcome == "saved" and step(me, sent)[0] == got and run(settings_flow.save_step(me.user_id, sent)) == got
    # A user's next save drops the answers nobody can ask for any more, and only theirs
    other = _user(2)
    step(other, req("account", {}))
    db.execute_sql("UPDATE usr.settings_saves SET saved_at = now() - interval '61 minutes'")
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


def test_a_save_lands_when_restate_is_out_of_reach(me, monkeypatch):
    team, user, sent = _team(me), SimpleNamespace(user_id=me.user_id), []

    async def call(*args, **kwargs):
        raise flows_client._untaken()

    async def send(command, key, message, *, idempotency_key):
        sent.append((command.object, key))
        return False
    monkeypatch.setattr(settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    monkeypatch.setattr(settings, "ai_agent_user_ids", [me.user_id])
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(flows_client, "send", send)
    assert run(route.update_preferences(NotificationPreferenceReq(lineup_alerts_enabled=True), user)).data.lineup_alerts_enabled
    run(checkins.set_autopilot(me.user_id, team.team_id, levels.Change(checkins=True)))
    assert Autopilot.get(Autopilot.team_id == team.team_id).paused_at is None
    assert sent == [("Calendar", "pre-game"), ("Team", str(team.team_id))]
    with pytest.raises(AppError):
        run(checkins.set_autopilot(me.user_id, team.team_id, levels.Change()))      # nothing to change: never sent
