"""
services/settings_flow.py: a save of settings as a durable flow, and what happens when the flows don't answer.
The rows are stubbed; each kind of save runs on a real Postgres in tests/integration/test_settings_flow_integration.py.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import AppError
from schemas.common import ApiStatus
from schemas.flows import (
    ACCOUNT_SAVE, CALENDAR_LOOK, TEAM_LOOK, SaveSettings, SettingsAnswer, SettingsRefusal, Timer,
)
from services import flows_client, settings_flow
from services.ai import levels

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
SAVED = SettingsAnswer(outcome="saved", timed=[])
GONE = SettingsAnswer(outcome="refused", timed=[], error=SettingsRefusal(
    status_code=404, error_code="TEAM_NOT_FOUND", message="Team not found"))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def flow(monkeypatch):
    f = SimpleNamespace(answer=SAVED, calls=[], writes=[], written=SAVED, sent=[], waited=[], on=True)

    async def call(command, key, message, *, idempotency_key):
        f.calls.append((command, key, message, idempotency_key))
        if isinstance(f.answer, Exception):
            raise f.answer
        return f.answer

    async def send(command, key, message, *, idempotency_key):
        f.sent.append((command, key, idempotency_key))
        return True

    async def wait_out(until):
        f.waited.append(until)

    async def run_db(name, fn, *args):
        if fn is settings_flow._pre_game_on:
            if isinstance(f.on, Exception):
                raise f.on
            return f.on
        f.writes.append(args)
        if isinstance(f.written, Exception):
            raise f.written
        return f.written
    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(flows_client, "send", send)
    monkeypatch.setattr(flows_client, "wait_out", wait_out)
    monkeypatch.setattr(settings_flow, "run_db", run_db)
    monkeypatch.setattr(settings_flow, "_now", lambda: NOW)
    return f


def test_a_save_goes_to_the_account_s_object_with_the_fields_as_sent(flow):
    run(settings_flow.put(11, "team", {"alert_minutes_before": 60, "email": None}, 21))
    run(settings_flow.put(11, "account", {}))
    (command, key, sent, first), (_, _, _, second) = flow.calls
    assert (command, key) == (ACCOUNT_SAVE, 11) and flow.writes == [] and flow.waited == []
    assert (sent.kind, sent.team_id, sent.values) == ("team", 21, {"alert_minutes_before": 60, "email": None})
    assert first != second      # each save is one of its own: the same values again aren't an old answer's


def test_a_refusal_is_the_error_the_route_would_have_given(flow):
    flow.answer = GONE
    with pytest.raises(AppError) as err:
        run(settings_flow.put(11, "team", {}, 21))
    exc = err.value
    assert (exc.status_code, exc.error_code, exc.api_status) == (404, "TEAM_NOT_FOUND", ApiStatus.NOT_FOUND)
    assert exc.message == "Team not found"


@pytest.mark.parametrize("answer, waits", [(flows_client._untaken(), False), (flows_client.FlowsUnavailable(), True),
                                           (SettingsAnswer(outcome="late", timed=[]), False)],
                         ids=["never reached Restate", "no answer", "too late"])
def test_a_save_is_written_here_when_the_flows_did_not(flow, answer, waits):
    """A save never fails because of the scheduler, and one that may still run is waited out first, so it
    can't write over what the user saves next."""
    flow.answer = answer
    flow.written = SettingsAnswer(outcome="saved", timed=[
        Timer(object="Calendar", key="pre-game", due_at=NOW), Timer(object="Team", key="21", due_at=NOW),
        Timer(object="Team", key="22", due_at=NOW + timedelta(hours=2))])
    run(settings_flow.put(11, "dime", {"checkins": True}, 21))
    ((user_id, req),) = flow.writes                          # with no `good_until`: nobody else is waiting
    assert (user_id, req.kind, req.values) == (11, "dime", {"checkins": True})
    assert flow.waited == ([req.good_until] if waits else [])
    # What the flow would have told is told by hand; a time still ahead is in the rows
    assert [(c, k) for c, k, _ in flow.sent] == [(CALENDAR_LOOK, "pre-game"), (TEAM_LOOK, "21")]


def test_a_refusal_of_the_write_made_here_is_raised_too(flow):
    flow.answer, flow.written = flows_client._untaken(), GONE
    with pytest.raises(AppError) as err:
        run(settings_flow.put(11, "team", {}, 21))
    assert err.value.status_code == 404 and flow.sent == []


def test_the_step_writes_nothing_once_its_caller_has_stopped_waiting(flow):
    req = SaveSettings(kind="account", values={}, good_until=NOW)
    assert run(settings_flow.save_step(11, req)) == SAVED and flow.writes == [(11, req, NOW)]
    flow.written = flows_client.TooLate()
    assert run(settings_flow.save_step(11, req)).outcome == "late"


def test_pre_game_looks_when_a_team_is_added_to_an_account_with_something_on(flow):
    run(settings_flow.team_added(11, 21))
    assert flow.sent == [(CALENDAR_LOOK, "pre-game", "look-pre-game-team-21")]
    flow.on = False
    run(settings_flow.team_added(11, 22))
    flow.on = RuntimeError("no database")        # the team is added all the same
    run(settings_flow.team_added(11, 23))
    assert len(flow.sent) == 1


def test_autopilot_cant_be_switched_on_with_check_ins_off():
    """The switch turns check-ins on, once: the same save run again would then turn them off."""
    with pytest.raises(AppError) as refused:
        levels.check(levels.Change(autopilot=True, checkins=False))
    assert (refused.value.status_code, refused.value.error_code) == (422, "AI_AUTOPILOT_INVALID")
    assert levels.check(levels.Change(autopilot=True, checkins=True)).checkins is True
    assert levels.check(levels.Change(autopilot=False, checkins=False)).checkins is False
