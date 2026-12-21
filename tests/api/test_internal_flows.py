"""
/v1/internal/flows/pickups/{id}/write|cancel|attempt: the Pickup object's steps (durable flows on
Restate, step 1). The flows service calls them with the pipeline token; a missing or wrong bearer is
refused, the right one reaches the (stubbed) step, and the routes stay out of the OpenAPI schema.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from core import pipeline_auth
from schemas.scheduled_pickup import PickupStepAnswer
from services import pickup_flow

WEMBY = 5104157
BASE = "/v1/internal/flows/pickups/41"
WRITE = {"user_id": 11, "team_id": 21, "add_player_id": WEMBY, "add_name": "Victor Wembanyama", "add_team": "SA",
         "scoring_period_id": 62, "nba_date": "2026-12-22", "not_before_at": "2026-12-22T22:00:00+00:00"}
DUE = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(pipeline_auth, "PIPELINE_API_TOKEN", "pipe-token")


AUTH = {"Authorization": "Bearer pipe-token"}


@pytest.mark.api
@pytest.mark.parametrize("step, body", [("write", WRITE), ("cancel", {"team_id": 21}), ("attempt", {})])
def test_the_steps_refuse_a_missing_or_wrong_bearer(client, token, step, body):
    assert client.post(f"{BASE}/{step}", json=body).status_code in (401, 403)
    assert client.post(f"{BASE}/{step}", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.api
def test_write_reaches_the_step_with_the_id_and_answers_its_outcome(client, token, monkeypatch):
    seen = []

    async def write(pickup_id, req):
        seen.append((pickup_id, req))
        return PickupStepAnswer(outcome="stored", due_at=DUE)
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
        return PickupStepAnswer(outcome="not_found")

    async def attempt(pickup_id):
        return PickupStepAnswer(outcome="waiting", due_at=DUE + timedelta(minutes=10))
    monkeypatch.setattr(pickup_flow, "cancel_step", cancel_step)
    monkeypatch.setattr(pickup_flow, "attempt", attempt)
    r = client.post(f"{BASE}/cancel", json={"team_id": 21}, headers=AUTH)
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "not_found"
    r = client.post(f"{BASE}/attempt", json={}, headers=AUTH)
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "waiting"


@pytest.mark.api
def test_the_steps_are_not_in_the_published_schema():
    from main import app
    paths = app.openapi()["paths"]
    assert "/v1/internal/jobs/pickups/run" in paths            # the real app's schema
    assert not any(p.startswith("/v1/internal/flows") for p in paths)
