"""`POST /hardware`: gofer's clock asks for a reading of the container's memory and processor, with the metrics proxy's token."""

import pytest
from fastapi.testclient import TestClient
from metrics_client import hardware, recording
from metrics_client.hardware import Container

from main import app

pytestmark = pytest.mark.api

FILES = {"/sys/fs/cgroup/cpu.stat": "usage_usec 60000000\n", "/sys/fs/cgroup/memory.current": "436000000\n"}


@pytest.fixture(autouse=True)
def started(monkeypatch):
    """As after `metrics_client.start`, with nowhere to send to."""
    monkeypatch.setattr("metrics_client.asgi.token_is", lambda said: said == "the-token")
    monkeypatch.setattr(hardware, "_own", Container(FILES.get))


def test_a_reading_each_time_it_is_asked():
    with recording() as points:
        assert TestClient(app).post("/hardware", headers={"Authorization": "Bearer the-token"}).status_code == 204
    assert [(point["metric"], point["value"]) for point in points] == [("service.memory", 436)]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer another"}])
def test_only_for_who_has_the_token(headers):
    with recording() as points:
        assert TestClient(app).post("/hardware", headers=headers).status_code == 401
    assert points == []
