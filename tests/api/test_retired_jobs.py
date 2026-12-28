"""The old event jobs' routes: a bearer is still asked for, and nothing runs."""

import pytest

EVENTS = {"events": [{"id": 7, "kind": "checkin.due", "keys": {"teams": [21]}}]}


@pytest.mark.api
@pytest.mark.parametrize("path, body", [("checkins/run", None), ("ai/questions/redact", None),
                                        ("events/dime", EVENTS), ("events/late-scratch", EVENTS)])
def test_a_retired_job_answers_410(client, monkeypatch, path, body):
    url = f"/v1/internal/jobs/{path}"
    monkeypatch.setenv("PIPELINE_API_TOKEN", "pipe-token")
    assert client.post(url, json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    r = client.post(url, json=body, headers={"Authorization": "Bearer pipe-token"})
    assert r.status_code == 410 and r.json()["error_code"] == "JOB_RETIRED"
