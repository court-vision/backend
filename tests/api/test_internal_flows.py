"""
/v1/internal/flows: the steps of the durable flows on Restate (scheduled pickups, stream lanes, asks, late
scratches, a team's looks, what has come in from outside, Dime's check-ins, settings) and the list of timers the rows call for. The flows
service calls them with the pipeline token; a missing or wrong bearer is refused, the right one reaches the (stubbed) step,
and the routes stay out of the OpenAPI schema.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from schemas.flows import (
    AskAnswer, CheckinAnswer, FactsAnswer, LaneAnswer, PickupAnswer, ScratchAnswer, SettingsAnswer, TeamAnswer, Timer, Timers,
)
from services.steps import (
    ask_flow,
    checkin_flow,
    facts_flow,
    flow_timers,
    lane_flow,
    late_scratch_flow,
    pickup_flow,
    settings_flow,
    team_flow,
)

WEMBY = 5104157
BASE = "/v1/internal/flows/pickups/41"
WRITE = {"user_id": 11, "team_id": 21, "add_player_id": WEMBY, "add_name": "Victor Wembanyama", "add_team": "SA",
         "scoring_period_id": 62, "nba_date": "2026-12-22", "not_before_at": "2026-12-22T22:00:00+00:00"}
DUE = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("PIPELINE_API_TOKEN", "pipe-token")


AUTH = {"Authorization": "Bearer pipe-token"}
FLOWS = "/v1/internal/flows"
UNTIL = "2026-12-23T20:00:13+00:00"
LANE = {"lane_id": 7, "user_id": 11, "holder_player_id": WEMBY, "holder_name": "Victor Wembanyama",
        "start_period": 64, "start_date": "2026-12-23", "end_period": 69, "end_date": "2026-12-27",
        "first_decision_at": "2026-12-23T20:00:00+00:00", "notify": "email", "projection": {}, "others": []}
PAUSE = {"lane_id": 7, "status": "paused"}
ASK = {"ask_id": 5, "user_id": 11, "conversation_id": 31, "what": "Start Wemby if he plays",
       "due_at": "2026-12-23T23:30:00+00:00"}
BEFORE = {"team_id": 21, "good_until": UNTIL}       # what the three carried before, while a caller still waited
SCRATCH = {"player_id": 1641705, "game_date": "2026-12-22", "verdict": "out", "previous_verdict": "available",
           "changed_at": "2026-12-22T22:40:00+00:00"}
HEARD = {"verdicts": [{"player_id": 1641705, "game_date": "2026-12-22"}], "news": [40]}
SAVE = {"kind": "team", "team_id": 21, "values": {"lineup_alerts_enabled": True}}
STEPS = [("pickups/41/write", WRITE), ("pickups/41/cancel", {"team_id": 21}), ("pickups/41/attempt", {}),
         ("lanes/21/write", LANE), ("lanes/21/update", PAUSE), ("lanes/21/decide", {}),
         ("asks/21/write", ASK), ("asks/21/cancel", {"ask_id": 5}), ("asks/21/run", {}),
         ("lanes/21/start", {**LANE, **BEFORE}), ("lanes/21/change", {**PAUSE, **BEFORE}), ("asks/21/store", {**ASK, **BEFORE}),
         ("questions/redact", {}),
         ("checkins/7/run", {"reservation_id": 55}), ("facts", {**HEARD, "schedule_moved": True}),
         ("timers", {}), ("late-scratches/answer", SCRATCH), ("teams/21/look", HEARD),
         ("accounts/11/write", {**SAVE, "asked_at": UNTIL}), ("accounts/11/save", {**SAVE, "good_until": UNTIL})]


@pytest.mark.api
@pytest.mark.parametrize("step, body", STEPS)
def test_the_steps_refuse_a_missing_or_wrong_bearer(client, token, step, body):
    assert client.post(f"{FLOWS}/{step}", json=body).status_code in (401, 403)
    assert client.post(f"{FLOWS}/{step}", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.api
def test_write_reaches_the_step_with_the_id_and_answers_its_outcome(client, token, monkeypatch):
    seen = []

    async def write(pickup_id, req):
        seen.append((pickup_id, req))
        return PickupAnswer(outcome="stored", due_at=DUE)
    monkeypatch.setattr(pickup_flow, "write", write)
    r = client.post(f"{BASE}/write", json=WRITE, headers=AUTH)
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "stored"
    assert r.json()["data"]["due_at"].startswith("2026-12-22T22:00:00")
    (pickup_id, req), = seen
    assert pickup_id == 41 and req.add_player_id == WEMBY and req.nba_date == date(2026, 12, 22)


@pytest.mark.api
def test_write_refuses_a_time_without_an_offset(client, token):
    r = client.post(f"{BASE}/write", json={**WRITE, "not_before_at": "2026-12-22T22:00:00"}, headers=AUTH)
    assert r.status_code == 422


@pytest.mark.api
def test_a_business_outcome_is_a_200_answer_not_an_error(client, token, monkeypatch):
    async def cancel_step(pickup_id, team_id):
        return PickupAnswer(outcome="not_found")

    async def attempt(pickup_id):
        return PickupAnswer(outcome="waiting", due_at=DUE + timedelta(minutes=10))
    monkeypatch.setattr(pickup_flow, "cancel_step", cancel_step)
    monkeypatch.setattr(pickup_flow, "attempt", attempt)
    r = client.post(f"{BASE}/cancel", json={"team_id": 21}, headers=AUTH)
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "not_found"
    r = client.post(f"{BASE}/attempt", json={}, headers=AUTH)
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "waiting"


@pytest.mark.api
def test_the_lane_and_ask_steps_reach_theirs_with_the_team_and_answer_the_next_look(client, token, monkeypatch):
    seen = []

    def step(name, answer):
        async def ran(team_id, *req):
            seen.append((name, team_id, *(type(r).__name__ for r in req)))
            return answer
        return ran
    looked = LaneAnswer(outcome="looked", due_at=DUE, timed=[{"pickup_id": 41, "due_at": DUE}], dropped=[])
    for name in ("write", "update_step", "decide", "start_step", "change_step"):
        monkeypatch.setattr(lane_flow, name, step(name, looked))
    for name in ("write", "cancel_step", "run", "store"):
        monkeypatch.setattr(ask_flow, name, step(name, AskAnswer(outcome="looked", due_at=DUE)))
    answers = [client.post(f"{FLOWS}/{path}", json=body, headers=AUTH) for path, body in STEPS[3:12]]
    assert [r.status_code for r in answers] == [200] * 9
    assert seen == [("write", 21, "TakeLane"), ("update_step", 21, "UpdateLane"), ("decide", 21),
                    ("write", 21, "TakeAsk"), ("cancel_step", 21, "CancelAsk"), ("run", 21),
                    ("start_step", 21, "StartLane"), ("change_step", 21, "ChangeLane"), ("store", 21, "ScheduleAsk")]
    lane, ask = answers[2].json()["data"], answers[5].json()["data"]
    assert lane["due_at"].startswith("2026-12-22T22:00:00") and lane["timed"][0]["pickup_id"] == 41
    assert ask["outcome"] == "looked" and ask["due_at"].startswith("2026-12-22T22:00:00")


@pytest.mark.api
def test_the_scratch_team_and_account_steps_reach_theirs_and_answer(client, token, monkeypatch):
    seen = []

    async def answer(req):
        seen.append((req.player_id, req.verdict, req.changed_at.isoformat()))
        return ScratchAnswer(outcome="again", teams=2, applied=1, emailed=2, due_at=DUE)

    async def look(team_id, req):
        seen.append((team_id, req.verdicts[0].player_id, req.news))
        return TeamAnswer(did="started a event check-in", due_at=DUE)

    async def save(user_id, req):
        seen.append((user_id, type(req).__name__, req.kind, req.team_id, req.values))
        return SettingsAnswer(outcome="saved", timed=[Timer(object="Team", key="21", due_at=DUE)])
    monkeypatch.setattr(late_scratch_flow, "answer", answer)
    monkeypatch.setattr(team_flow, "look", look)
    monkeypatch.setattr(settings_flow, "write_step", save)
    monkeypatch.setattr(settings_flow, "save_step", save)
    scratch, team, written, saved = (client.post(f"{FLOWS}/{path}", json=body, headers=AUTH) for path, body in STEPS[-4:])
    assert [r.status_code for r in (scratch, team, written, saved)] == [200] * 4
    assert seen == [(1641705, "out", "2026-12-22T22:40:00+00:00"), (21, 1641705, [40]),
                    (11, "TakeSettings", "team", 21, {"lineup_alerts_enabled": True}),
                    (11, "SaveSettings", "team", 21, {"lineup_alerts_enabled": True})]
    assert (scratch.json()["data"]["outcome"], scratch.json()["data"]["applied"]) == ("again", 1)
    assert team.json()["data"]["due_at"].startswith("2026-12-22T22:00:00")
    assert written.json()["data"]["timed"][0]["key"] == saved.json()["data"]["timed"][0]["key"] == "21"


@pytest.mark.api
def test_what_came_in_is_answered_with_the_teams_that_hear_it(client, token, monkeypatch):
    seen = []

    async def take(req):
        seen.append((req.verdicts[0].player_id, req.news, req.schedule_moved))
        return FactsAnswer(did="told one", heard=[{"team_id": 21, "heard": HEARD}],
                           timed=[Timer(object="Team", key="22", due_at=DUE)])
    monkeypatch.setattr(facts_flow, "take", take)
    r = client.post(f"{FLOWS}/facts", json={**HEARD, "schedule_moved": True}, headers=AUTH)
    assert r.status_code == 200 and seen == [(1641705, [40], True)]
    data = r.json()["data"]
    assert data["heard"] == [{"team_id": 21, "heard": HEARD}] and data["timed"][0]["key"] == "22"
    assert client.post(f"{FLOWS}/facts", json={**HEARD, "news": ["40; DROP"]}, headers=AUTH).status_code == 422


@pytest.mark.api
def test_timers_answers_every_row_that_waits(client, token, monkeypatch):
    async def timers():
        return Timers(timers=[Timer(object="Lane", key="21", due_at=DUE)])
    monkeypatch.setattr(flow_timers, "timers", timers)
    r = client.post(f"{FLOWS}/timers", headers=AUTH)
    assert r.status_code == 200
    (timer,) = r.json()["data"]["timers"]
    assert (timer["object"], timer["key"]) == ("Lane", "21")


@pytest.mark.api
def test_the_steps_are_not_in_the_published_schema():
    from main import app
    paths = app.openapi()["paths"]
    assert "/v1/internal/jobs/lineup/evaluate" in paths         # the real app's schema
    assert not any(p.startswith("/v1/internal/flows") for p in paths)


@pytest.mark.api
def test_a_check_in_is_run_to_its_end_with_the_budget_its_start_put_by(client, token, monkeypatch):
    seen = []

    async def run(checkin_id, req):
        seen.append((checkin_id, req.reservation_id))
        return CheckinAnswer(outcome="done")
    monkeypatch.setattr(checkin_flow, "run", run)
    resp = client.post(f"{FLOWS}/checkins/7/run", json={"reservation_id": 55}, headers=AUTH)
    assert resp.status_code == 200 and resp.json()["data"] == {"outcome": "done"}
    assert client.post(f"{FLOWS}/checkins/7/run", json={}, headers=AUTH).status_code == 200
    assert seen == [(7, 55), (7, None)]
