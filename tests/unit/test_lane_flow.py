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
from schemas.flows import LANE_CHANGE, LANE_START, ChangeLane, LaneAnswer, StartLane
from services.clients import flows_client
from services.steps import lane_flow
from services.moves import stream_lane_service as svc

WEMBY = 5104157
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def soon():
    return datetime.now(timezone.utc) + timedelta(seconds=10)


def lane(**kw):
    base = dict(id=7, team_id=21, user_id=11, holder_player_id=WEMBY, holder_name="Victor Wembanyama", holder_team="SA",
                original_player_id=WEMBY, original_name="Victor Wembanyama", start_period=64, end_period=69,
                end_date=date(2026, 12, 27), status="active", notify="email", next_period=65,
                next_decision_at=NOW + timedelta(hours=4), attempts=0, reason=None, detail=None, projection=None,
                created_at=NOW, updated_at=NOW, ended_at=None)
    return SimpleNamespace(**{**base, **kw})


def start_req(**kw):
    base = dict(lane_id=7, user_id=11, team_id=21, holder_player_id=WEMBY, holder_name="Victor Wembanyama",
                start_period=64, start_date=date(2026, 12, 23), end_period=69, end_date=date(2026, 12, 27),
                first_decision_at=NOW, notify="email", projection={"days": []}, others=[], good_until=soon())
    return StartLane(**{**base, **kw})


def change_req(**kw):
    return ChangeLane(**{**dict(lane_id=7, team_id=21, good_until=soon()), **kw})


@pytest.fixture
def flow(monkeypatch):
    """The rows a step reads and writes, and Restate's answers: `answer` is returned (or raised) by the
    command, and `calls` holds what was sent."""
    f = SimpleNamespace(row=lane(), inserted=[], applied=[], dropped=[], calls=[], answer=None, waited=[],
                        due_at=NOW + timedelta(hours=4), waiting=[(501, NOW + timedelta(hours=1))], fail=None)

    async def run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def insert(lane_fields, event_fields, others, good_until):
        if f.fail:
            raise f.fail
        f.inserted.append((lane_fields, event_fields, others))
        f.row = lane(id=lane_fields["id"])
        return f.row

    async def apply_change(row, req, now):
        if f.fail:
            raise f.fail
        f.applied.append(req)
        f.row = lane(status=req.status or row.status, notify=req.notify or row.notify)
        return list(f.dropped)

    async def call(command, key, message, *, idempotency_key):
        f.calls.append((command, key, message, idempotency_key))
        if isinstance(f.answer, Exception):
            raise f.answer
        return f.answer

    async def wait_out(until):
        f.waited.append(until)

    monkeypatch.setattr(flows_client.settings, "restate_ingress_url", "http://restate:8080")
    monkeypatch.setattr(flows_client, "call", call)
    monkeypatch.setattr(flows_client, "wait_out", wait_out)
    monkeypatch.setattr(lane_flow, "run_db", run_db)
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
def test_a_start_is_sent_under_the_team_and_answers_the_lane(flow):
    flow.answer = answer("stored", lane())
    req = start_req()
    got = run(lane_flow.start(req))
    assert flow.calls == [(LANE_START, 21, req, "lane-7-start")]
    assert got.id == 7 and got.holder.name == "Victor Wembanyama" and flow.waited == []


@pytest.mark.unit
@pytest.mark.parametrize("outcome, error", [("exists", svc.StreamLaneExists), ("limit", svc.StreamLaneLimit)])
def test_a_refused_start_raises_as_the_insert_would(flow, outcome, error):
    flow.answer = answer(outcome)
    with pytest.raises(error):
        run(lane_flow.start(start_req()))
    assert flow.waited == []


@pytest.mark.unit
def test_a_start_whose_answer_is_lost_waits_until_the_database_is_final(flow):
    flow.answer = lost()
    req = start_req()
    assert run(lane_flow.start(req)).id == 7 and flow.waited == [req.good_until]     # it got in
    flow.row = None
    with pytest.raises(flows_client.FlowsUnavailable):                               # it didn't, and never will
        run(lane_flow.start(req))


@pytest.mark.unit
def test_a_start_restate_never_had_fails_at_once(flow):
    flow.answer, flow.row = lost(maybe_taken=False), None
    with pytest.raises(flows_client.FlowsUnavailable):
        run(lane_flow.start(start_req()))
    assert flow.waited == []


@pytest.mark.unit
@pytest.mark.parametrize("got", [answer("stored"), LaneAnswer(outcome="stored", lane={"id": 7}, timed=[], dropped=[]),
                                 answer("late")])
def test_a_start_answer_the_desk_cannot_use_is_settled_as_a_lost_one(flow, got):
    flow.answer = got
    assert run(lane_flow.start(start_req())).id == 7 and len(flow.waited) == 1


@pytest.mark.unit
def test_a_change_is_sent_with_a_key_of_its_own_each_time(flow):
    flow.answer = answer("changed", lane(status="paused"))
    assert run(lane_flow.change(change_req(status="paused"))).status == "paused"
    run(lane_flow.change(change_req(status="paused")))
    (one, key, _, first), (_, _, _, second) = flow.calls
    assert (one, key) == (LANE_CHANGE, 21) and first != second and first.startswith("lane-7-change-")


@pytest.mark.unit
@pytest.mark.parametrize("outcome, error", [("busy", svc.StreamLaneBusy), ("ended", svc.StreamLaneEnded),
                                            ("not_found", NotFoundError)])
def test_a_refused_change_raises_what_the_desk_shows(flow, outcome, error):
    flow.answer = answer(outcome)
    with pytest.raises(error):
        run(lane_flow.change(change_req(status="paused")))
    assert flow.applied == []


@pytest.mark.unit
@pytest.mark.parametrize("change", [dict(status="paused"), dict(status="ended"), dict(notify="desk")])
def test_a_stop_restate_does_not_answer_is_done_here(flow, change):
    """However late: the owner can always stop a lane."""
    flow.answer = lost()
    req = change_req(**change, good_until=NOW - timedelta(days=1))
    got = run(lane_flow.change(req))
    assert flow.applied == [req] and flow.waited == []
    assert (got.status, got.notify) == (change.get("status", "active"), change.get("notify", "email"))


@pytest.mark.unit
def test_a_resume_restate_does_not_answer_either_got_in_or_did_not_happen(flow):
    """Only the object holds the timer a resumed lane needs, so it is never resumed here."""
    flow.answer, flow.row = lost(), lane(status="paused")
    req = change_req(status="active", next_period=65, next_decision_at=NOW)
    with pytest.raises(flows_client.FlowsUnavailable):
        run(lane_flow.change(req))
    flow.row = lane()
    assert run(lane_flow.change(req)).status == "active"
    assert flow.applied == [] and flow.waited == [req.good_until] * 2


# ---- steps -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_the_start_step_stores_the_lane_and_says_what_to_time(flow):
    got = run(lane_flow.start_step(21, start_req(others=[dict(lane_id=5, attempts=2, projection={"days": []})])))
    ((fields, event, others),) = flow.inserted
    assert (fields["id"], fields["team"], fields["next_decision_at"], fields["attempts"]) == (7, 21, NOW, 0)
    assert event["action"] == "started" and others == [(5, 2, {"days": []})]
    assert got.outcome == "stored" and got.lane["id"] == 7 and got.due_at == flow.due_at
    assert [(t.pickup_id, t.due_at) for t in got.timed] == flow.waiting


@pytest.mark.unit
def test_a_start_step_past_its_caller_stores_nothing_but_finds_what_an_earlier_run_stored(flow):
    late = start_req(good_until=NOW - timedelta(days=1))
    assert run(lane_flow.start_step(21, late)).outcome == "stored"       # the row is there: the same step again
    flow.inserted.clear()
    flow.row = None
    assert run(lane_flow.start_step(21, late)).outcome == "late" and flow.inserted == []


@pytest.mark.unit
@pytest.mark.parametrize("error, outcome", [(svc.StreamLaneExists(), "exists"), (svc.StreamLaneLimit(), "limit")])
def test_a_refusal_is_an_answer_not_an_error(flow, error, outcome):
    flow.fail = error
    got = run(lane_flow.start_step(21, start_req()))
    assert got.outcome == outcome and got.lane is None and got.due_at == flow.due_at   # the team's other lanes'


@pytest.mark.unit
def test_a_step_for_another_team_than_its_object_does_nothing(flow):
    assert run(lane_flow.start_step(24, start_req())).outcome == "not_found"
    assert run(lane_flow.change_step(24, change_req(status="ended"))).outcome == "not_found"
    assert flow.inserted == [] and flow.applied == []


@pytest.mark.unit
def test_the_change_step_answers_what_it_did_and_the_pickups_it_called_off(flow):
    flow.dropped, flow.due_at, flow.waiting = [501], None, []
    got = run(lane_flow.change_step(21, change_req(status="paused", reason="paused_by_user")))
    assert got.outcome == "changed" and got.lane["status"] == "paused"
    assert got.dropped == [501] and got.due_at is None and got.timed == []


@pytest.mark.unit
def test_the_change_step_run_again_changes_nothing(flow):
    flow.row = lane(status="paused")
    late = change_req(status="paused", good_until=NOW - timedelta(days=1))
    assert run(lane_flow.change_step(21, late)).outcome == "changed" and flow.applied == []


@pytest.mark.unit
def test_a_notify_change_beside_a_status_it_already_has_leaves_the_status_alone(flow):
    run(lane_flow.change_step(21, change_req(status="active", notify="desk")))
    (req,) = flow.applied
    assert req.status is None and req.notify == "desk"


@pytest.mark.unit
@pytest.mark.parametrize("row, error, late, outcome", [
    (None, None, False, "not_found"),
    (lane(status="ended"), None, False, "ended"),
    (lane(), svc.StreamLaneBusy(), False, "busy"),
    (lane(), svc.StreamLaneEnded(), False, "ended"),
    (lane(), None, True, "late"),
])
def test_a_change_that_cannot_be_made_is_an_answer(flow, row, error, late, outcome):
    flow.row, flow.fail = row, error
    req = change_req(status="paused", **({"good_until": NOW - timedelta(days=1)} if late else {}))
    assert run(lane_flow.change_step(21, req)).outcome == outcome and flow.applied == []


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
