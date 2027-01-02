"""
A team's stream lanes as a durable flow (services/steps/lane_flow.py): the commands the desk's routes send to
the Lane object, and the steps the flows service calls back. The database, the lane service and Restate
are faked; tests/integration/test_flows_everywhere_integration.py runs the steps on a real Postgres.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import NotFoundError
from schemas.flows import LANE_TAKE, LANE_UPDATE, ChangeLane, LaneAnswer, StartLane, TakeLane, UpdateLane
from services.clients import flows_client
from services.steps import lane_flow
from services.moves import stream_lane_service as svc

WEMBY = 5104157
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def lane(**kw):
    base = dict(id=7, team_id=21, user_id=11, holder_player_id=WEMBY, holder_name="Victor Wembanyama", holder_team="SA",
                original_player_id=WEMBY, original_name="Victor Wembanyama", start_period=64, end_period=69,
                end_date=date(2026, 12, 27), status="active", notify="email", next_period=65,
                next_decision_at=NOW + timedelta(hours=4), attempts=0, reason=None, detail=None, projection=None,
                created_at=NOW, updated_at=NOW, ended_at=None)
    return SimpleNamespace(**{**base, **kw})


PLANNED = {"as_of": NOW.isoformat(), "value": 0.0, "hold_value": 0.0, "gain": 0.0, "adds": 0, "rehold_after": 0, "days": []}
TAKE = dict(lane_id=7, user_id=11, holder_player_id=WEMBY, holder_name="Victor Wembanyama", start_period=64,
            start_date=date(2026, 12, 23), end_period=69, end_date=date(2026, 12, 27), first_decision_at=NOW, notify="email",
            projection=PLANNED, others=[])
GONE = flows_client.HandedOver(None)                     # Restate has it, and no answer came within a moment


def take(**kw):
    return TakeLane(**{**TAKE, **kw})


def change(**kw):
    return UpdateLane(**{**dict(lane_id=7), **kw})


@pytest.fixture
def flow(monkeypatch):
    """The rows a step reads and writes, and Restate: `sent` is what comes of a command that is handed over (or raised
    for it), and `calls` holds what was."""
    f = SimpleNamespace(row=lane(), inserted=[], applied=[], dropped=[], calls=[], sent=None, asked=(0, False),
                        due_at=NOW + timedelta(hours=4), waiting=[(501, NOW + timedelta(hours=1))], fail=None, refuse=None)

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def insert(lane_fields, event_fields, others):
        f.inserted.append((lane_fields, event_fields, others))
        f.row = lane(id=lane_fields["id"], **(dict(status="ended", reason=f.refuse) if f.refuse else {}))
        return f.row

    async def apply_change(row, req, now):
        if f.fail:
            raise f.fail
        f.applied.append(req)
        f.row = lane(status=req.status or row.status, notify=req.notify or row.notify)
        return list(f.dropped)

    async def hand_over(command, key, message, *, idempotency_key, step):
        f.calls.append((command, key, message, idempotency_key))
        if isinstance(f.sent, Exception):
            raise f.sent
        return f.sent if isinstance(f.sent, flows_client.HandedOver) else flows_client.HandedOver(f.sent)

    monkeypatch.setattr(flows_client, "hand_over", hand_over)
    monkeypatch.setattr(lane_flow, "run_db", run_db)
    monkeypatch.setattr(lane_flow, "_asked", lambda team_id, player_id: f.asked)
    monkeypatch.setattr(lane_flow, "_insert_lane", insert)
    monkeypatch.setattr(lane_flow, "_team_lane", lambda team_id, lane_id: f.row)
    monkeypatch.setattr(lane_flow, "_lane_timers", lambda team_id, now: (f.due_at, f.waiting))
    monkeypatch.setattr(svc.StreamLaneService, "apply_change", staticmethod(apply_change))
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    return f


def lost(maybe_taken=True):
    exc = flows_client.FlowsUnavailable()
    exc.maybe_taken = maybe_taken
    return exc


def answer(outcome, row=None):
    body = svc.lane_schema(row).model_dump(mode="json") if row is not None else None
    return LaneAnswer(outcome=outcome, lane=body, timed=[], dropped=[])


# ---- commands --------------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("sent", [answer("stored", lane()), GONE])
def test_a_lane_is_started_once_restate_has_it(flow, sent):
    flow.sent, flow.asked, flow.row = sent, (2, False), None
    got = run(lane_flow.start(21, take()))
    assert flow.calls == [(LANE_TAKE, 21, take(), f"{WEMBY}-2")]      # the third lane on this spot
    assert (got.id, got.team_id, got.status, got.next_period, got.next_decision_at) == (7, 21, "active", 64, NOW)
    assert got.holder.name == got.original.name == "Victor Wembanyama"


@pytest.mark.unit
def test_a_spot_that_a_lane_streams_is_refused_without_asking(flow):
    flow.asked = (1, True)
    with pytest.raises(svc.StreamLaneExists):
        run(lane_flow.start(21, take()))
    assert flow.calls == []


@pytest.mark.unit
@pytest.mark.parametrize("sent, error", [
    (flows_client.HandedOver(None, ours=False), svc.StreamLaneExists),              # another client's came first
    (flows_client.HandedOver(None, ours=None), flows_client.FlowsUnavailable),      # ours that broke off, or another's
    (flows_client.HandedOver(answer("stored", lane(id=8)), ours=None), svc.StreamLaneExists),     # another's: its answer says so
    (answer("exists"), svc.StreamLaneExists), (answer("limit"), svc.StreamLaneLimit), (answer("not_found"), NotFoundError),
    (lost(maybe_taken=False), flows_client.FlowsUnavailable)])
def test_a_lane_that_did_not_start(flow, sent, error):
    flow.sent = sent
    with pytest.raises(error):
        run(lane_flow.start(21, take()))
    assert flow.inserted == []


@pytest.mark.unit
def test_ours_that_was_sent_again_and_answered_is_ours(flow):
    flow.sent = flows_client.HandedOver(answer("stored", lane()), ours=None)
    assert run(lane_flow.start(21, take())).id == 7


@pytest.mark.unit
def test_a_change_is_sent_with_a_key_of_its_own_each_time(flow):
    flow.sent = answer("changed", lane(status="paused"))
    assert run(lane_flow.update(21, change(status="paused"), lane())).status == "paused"
    run(lane_flow.update(21, change(status="paused"), lane()))
    (one, key, _, first), (_, _, _, second) = flow.calls
    assert (one, key) == (LANE_UPDATE, 21) and first != second and first.startswith("7-")
    assert flow.applied == []       # the flow did it


@pytest.mark.unit
@pytest.mark.parametrize("outcome, error", [("busy", svc.StreamLaneBusy), ("ended", svc.StreamLaneEnded),
                                            ("not_found", NotFoundError)])
def test_a_refused_change_raises_what_the_desk_shows(flow, outcome, error):
    flow.sent = answer(outcome)
    with pytest.raises(error):
        run(lane_flow.update(21, change(status="paused"), lane()))
    assert flow.applied == []


@pytest.mark.unit
@pytest.mark.parametrize("sent", [GONE, lost(), lost(maybe_taken=False)])
@pytest.mark.parametrize("what", [dict(status="paused"), dict(status="ended"), dict(notify="desk")])
def test_a_stop_without_an_answer_is_done_here_too(flow, sent, what):
    """The owner can always stop a lane."""
    flow.sent = sent
    got = run(lane_flow.update(21, change(**what), lane()))
    assert flow.applied == [change(**what)]
    assert (got.status, got.notify) == (what.get("status", "active"), what.get("notify", "email"))


@pytest.mark.unit
@pytest.mark.parametrize("sent, says", [(GONE, "It will be, right after"), (lost(maybe_taken=False), "can't be reached either")])
@pytest.mark.parametrize("status, word", [("ended", "stopped"), ("paused", "paused")])
def test_a_lane_that_is_still_being_saved_is_stopped_or_paused_in_line_behind_it(flow, sent, says, status, word):
    flow.sent, flow.row = sent, None
    with pytest.raises(flows_client.FlowsUnavailable, match=f"still being saved, so it isn't {word} yet") as refused:
        run(lane_flow.update(21, change(status=status), None))
    assert says in refused.value.message and len(flow.calls) == 1


@pytest.mark.unit
def test_a_resume_is_made_once_restate_has_it_and_never_here(flow):
    """Only the object holds the timer that a resumed lane needs."""
    flow.sent = GONE
    resume = change(status="active", next_period=65, next_decision_at=NOW)
    got = run(lane_flow.update(21, resume, lane(status="paused", reason="paused_by_user", next_decision_at=None)))
    assert (got.status, got.next_period, got.next_decision_at, got.reason) == ("active", 65, NOW, None)
    flow.sent = lost(maybe_taken=False)
    with pytest.raises(flows_client.FlowsUnavailable):
        run(lane_flow.update(21, resume, lane(status="paused")))
    assert flow.applied == []


@pytest.mark.unit
def test_a_pause_of_a_lane_that_reads_paused_is_not_over_until_restate_has_it(flow):
    """A resume may still be on its way to the row: the pause has to come after it."""
    flow.row = lane(status="paused")
    flow.sent = GONE
    assert run(lane_flow.update(21, change(status="paused"), flow.row)).status == "paused"
    for flow.sent in (lost(), lost(maybe_taken=False)):
        with pytest.raises(flows_client.FlowsUnavailable):
            run(lane_flow.update(21, change(status="paused"), flow.row))
    assert len(flow.calls) == 3 and flow.applied == []


@pytest.mark.unit
@pytest.mark.parametrize("unusable", [None, {"id": 7}])
def test_an_answer_the_desk_cannot_read_is_an_error(flow, unusable):
    flow.sent = LaneAnswer(outcome="changed", lane=unusable, timed=[], dropped=[])
    with pytest.raises(flows_client.FlowsUnavailable):
        run(lane_flow.update(21, change(status="paused"), lane()))


# ---- steps -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_the_write_stores_the_lane_and_says_what_to_time(flow):
    got = run(lane_flow.write(21, take(others=[dict(lane_id=5, attempts=2, projection={"days": []})])))
    ((fields, event, others),) = flow.inserted
    assert (fields["id"], fields["team"], fields["next_decision_at"], fields["attempts"]) == (7, 21, NOW, 0)
    assert event["action"] == "started" and others == [(5, 2, {"days": []})]
    assert got.outcome == "stored" and got.lane["id"] == 7 and got.due_at == flow.due_at
    assert [(t.pickup_id, t.due_at) for t in got.timed] == flow.waiting


@pytest.mark.unit
@pytest.mark.parametrize("why, outcome", [("already_streaming", "exists"), ("too_many_lanes", "limit")])
def test_a_lane_that_can_start_no_more_is_an_answer_not_an_error(flow, why, outcome):
    flow.refuse = why
    got = run(lane_flow.write(21, take()))
    assert (got.outcome, got.lane["status"], got.lane["reason"]) == (outcome, "ended", why)
    assert got.due_at == flow.due_at                                  # the team's other lanes'


@pytest.mark.unit
@pytest.mark.parametrize("stored", [None, lane(team_id=24)])
def test_a_lane_whose_team_is_gone_or_whose_id_is_another_teams(flow, monkeypatch, stored):
    monkeypatch.setattr(lane_flow, "_insert_lane", lambda *a: stored)
    assert run(lane_flow.write(21, take())).outcome == "not_found"


@pytest.mark.unit
def test_the_update_answers_what_it_did_and_the_pickups_it_called_off(flow):
    flow.dropped, flow.due_at, flow.waiting = [501], None, []
    got = run(lane_flow.update_step(21, change(status="paused", reason="paused_by_user")))
    assert got.outcome == "changed" and got.lane["status"] == "paused"
    assert got.dropped == [501] and got.due_at is None and got.timed == []


@pytest.mark.unit
def test_the_update_run_again_changes_nothing(flow):
    flow.row = lane(status="paused")
    assert run(lane_flow.update_step(21, change(status="paused"))).outcome == "changed" and flow.applied == []


@pytest.mark.unit
def test_a_notify_change_beside_a_status_it_already_has_leaves_the_status_alone(flow):
    run(lane_flow.update_step(21, change(status="active", notify="desk")))
    (req,) = flow.applied
    assert req.status is None and req.notify == "desk"


@pytest.mark.unit
@pytest.mark.parametrize("row, error, outcome", [
    (None, None, "not_found"), (lane(status="ended"), None, "ended"),
    (lane(), svc.StreamLaneBusy(), "busy"), (lane(), svc.StreamLaneEnded(), "ended")])
def test_a_change_that_cannot_be_made_is_an_answer(flow, row, error, outcome):
    flow.row, flow.fail = row, error
    assert run(lane_flow.update_step(21, change(status="paused"))).outcome == outcome and flow.applied == []


@pytest.mark.unit
def test_what_was_sent_before_the_new_commands_still_ends_with_its_caller(flow):
    """Its caller waited, and then took the database for final."""
    past, soon = datetime.now(timezone.utc) - timedelta(seconds=1), datetime.now(timezone.utc) + timedelta(seconds=10)
    start = StartLane(**TAKE, team_id=21, good_until=past)
    assert run(lane_flow.start_step(21, start)).outcome == "stored"       # the row is there: the same step again
    flow.inserted.clear()
    flow.row = None
    assert run(lane_flow.start_step(21, start)).outcome == "late" and flow.inserted == []
    assert run(lane_flow.start_step(21, start.model_copy(update={"good_until": soon}))).outcome == "stored"

    flow.row = lane(status="paused")
    resume = ChangeLane(lane_id=7, team_id=21, status="active", good_until=past)
    assert run(lane_flow.change_step(21, resume)).outcome == "late" and flow.applied == []
    assert run(lane_flow.change_step(21, resume.model_copy(update={"good_until": soon}))).outcome == "changed"
    assert run(lane_flow.change_step(21, resume.model_copy(update={"status": "ended"}))).outcome == "changed"  # never too late


@pytest.mark.unit
def test_a_look_decides_emails_each_notice_and_says_when_to_look_next(flow, monkeypatch):
    decided, told = [], []

    async def decide_due(now, team_id):
        decided.append(team_id)
        return ["paused", "missed"]

    async def lane_notice(notice):
        told.append(notice)
    monkeypatch.setattr(svc.StreamLaneService, "decide_due", staticmethod(decide_due))
    monkeypatch.setattr(lane_flow.flow_emails, "lane_notice", lane_notice)
    flow.due_at = datetime.now(timezone.utc) + timedelta(hours=20)
    got = run(lane_flow.decide(21))
    assert decided == [21] and told == ["paused", "missed"]
    assert got.outcome == "looked" and got.due_at == flow.due_at and [t.pickup_id for t in got.timed] == [501]


@pytest.mark.unit
def test_a_look_that_leaves_a_decision_due_does_not_look_again_at_once(flow, monkeypatch):
    async def decide_due(now, team_id):
        return []
    monkeypatch.setattr(svc.StreamLaneService, "decide_due", staticmethod(decide_due))
    flow.due_at = NOW - timedelta(days=1)
    assert run(lane_flow.decide(21)).due_at > datetime.now(timezone.utc) + timedelta(seconds=20)
    flow.due_at = None                 # no lane left to decide
    assert run(lane_flow.decide(21)).due_at is None


@pytest.mark.unit
def test_with_roster_writes_off_the_due_decisions_are_put_off(flow, monkeypatch):
    released = []
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    monkeypatch.setattr(lane_flow, "_release_due_lanes", lambda now, until, team_id: released.append(
        (until - now, team_id)) or 1)
    monkeypatch.setattr(svc.StreamLaneService, "decide_due", staticmethod(lambda *a: pytest.fail("decided")))
    assert run(lane_flow.decide(21)).outcome == "looked" and released == [(svc.RETRY, 21)]
