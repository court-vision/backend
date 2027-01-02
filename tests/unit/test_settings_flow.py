"""
services/steps/settings_flow.py: a save of settings as a durable flow, and what happens when the flows don't answer.
The rows are stubbed; each kind of save runs on a real Postgres in tests/integration/test_settings_flow_integration.py.
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import AppError
from schemas.common import ApiStatus
from schemas.flows import ACCOUNT_TAKE, TEAM_LOOK, SaveSettings, SettingsAnswer, SettingsRefusal
from services.clients import flows_client
from services.moves import pre_game
from services.steps import settings_flow
from services.moves import levels

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
SAVED = SettingsAnswer(outcome="saved", timed=[])
GONE = SettingsAnswer(outcome="refused", timed=[], error=SettingsRefusal(
    status_code=404, error_code="TEAM_NOT_FOUND", message="Team not found"))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def flow(monkeypatch):
    """`comes`: what handing the command over returns, or raises. `written`: what the step says when it runs here."""
    f = SimpleNamespace(comes=flows_client.HandedOver(SAVED), calls=[], writes=[], written=SAVED, sent=[], on=True)

    async def hand_over(command, key, message, *, idempotency_key, step):
        f.calls.append((command, key, message, idempotency_key))
        if isinstance(f.comes, Exception):
            raise f.comes
        return f.comes

    async def send(command, key, message, *, idempotency_key):
        f.sent.append((command, key, idempotency_key))
        return True

    async def run_db(name, fn, *args):
        if fn is pre_game.on_team:
            if isinstance(f.on, Exception):
                raise f.on
            return f.on
        f.writes.append(args)
        if isinstance(f.written, Exception):
            raise f.written
        return f.written
    monkeypatch.setattr(flows_client, "hand_over", hand_over)
    monkeypatch.setattr(flows_client, "send", send)
    monkeypatch.setattr(settings_flow, "run_db", run_db)
    monkeypatch.setattr(settings_flow, "_now", lambda: NOW)
    return f


def test_a_save_goes_to_the_account_s_object_with_the_fields_as_sent(flow):
    run(settings_flow.put(11, "team", {"alert_minutes_before": 60, "email": None}, 21))
    run(settings_flow.put(11, "account", {}))
    (command, key, sent, first), (_, _, _, second) = flow.calls
    assert (command, key) == (ACCOUNT_TAKE, 11) and flow.writes == []
    assert (sent.kind, sent.team_id, sent.asked_at) == ("team", 21, NOW)
    assert sent.values == {"alert_minutes_before": 60, "email": None}
    assert first != second      # each save is one of its own: the same values again aren't an old answer's


@pytest.mark.parametrize("in_time", [True, False])
def test_a_refusal_is_the_error_the_route_would_have_given(flow, in_time):
    flow.comes, flow.written = flows_client.HandedOver(GONE if in_time else None), GONE
    with pytest.raises(AppError) as err:
        run(settings_flow.put(11, "team", {}, 21))
    exc = err.value
    assert (exc.status_code, exc.error_code, exc.api_status) == (404, "TEAM_NOT_FOUND", ApiStatus.NOT_FOUND)
    assert exc.message == "Team not found"


def test_a_save_with_no_answer_yet_is_in_force_all_the_same(flow):
    """The next save is worked out from what is stored. The flow finds this one done, and tells the teams."""
    flow.comes = flows_client.HandedOver(None)
    run(settings_flow.put(11, "dime", {"checkins": True}, 21))
    assert flow.writes == [(11, flow.calls[0][2])] and flow.sent == []


@pytest.mark.parametrize("failed", [flows_client._untaken(), flows_client.FlowsUnavailable()], ids=["not taken", "can't tell"])
def test_a_save_restate_did_not_take_is_an_error_and_written_nowhere(flow, failed):
    flow.comes = failed
    with pytest.raises(flows_client.FlowsUnavailable):
        run(settings_flow.put(11, "dime", {"checkins": True}, 21))
    assert flow.writes == []


def test_the_old_step_writes_nothing_once_its_caller_has_stopped_waiting(flow):
    req = SaveSettings(kind="account", values={}, good_until=NOW)
    assert run(settings_flow.save_step(11, req)) == SAVED and flow.writes == [(11, req, NOW)]
    flow.written = flows_client.TooLate()
    assert run(settings_flow.save_step(11, req)).outcome == "late"


def test_a_team_added_to_an_account_with_something_on_is_looked_at(flow):
    run(settings_flow.team_added(11, 21))
    assert flow.sent == [(TEAM_LOOK, 21, "team-added-21")]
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
