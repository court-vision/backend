"""The NBA's reads, which run in threads of their own, are measured like every other read of a provider."""

import asyncio
import threading

import pytest
import pytest_asyncio
from metrics_client import recording

from cv_core.errors import ProviderTimeout
from cv_core.resilience import NetworkError
from services.providers import blocking

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest_asyncio.fixture(autouse=True)
async def threads(monkeypatch):
    monkeypatch.setattr(blocking.settings, "nba_max_in_flight", 1)
    yield
    await blocking.stop_blocking_provider_runtime()


def only(points):
    """How the one read ended, once it is sure that the point says nothing of what the NBA said."""
    (point,) = points
    assert (point["metric"], point["subject"]) == ("provider.read", "nba") and point["value"] >= 0
    assert "labels" not in point and "detail" not in point
    return point["outcome"], point.get("why")


async def test_a_read_that_went_well():
    with recording() as points:
        assert await blocking.run_blocking_provider("nba", "scoreboard", lambda day: [day], "2026-12-28") == ["2026-12-28"]
    assert only(points) == ("ok", None)


async def test_a_read_that_failed_hands_its_error_on():
    error = NetworkError("NBA live API timeout: Wembanyama")

    def fail():
        raise error

    with recording() as points, pytest.raises(NetworkError) as raised:
        await blocking.run_blocking_provider("nba", "scoreboard", fail)
    assert raised.value is error
    assert only(points) == ("failed", "NetworkError")


async def test_a_read_that_waited_too_long_for_its_turn(monkeypatch):
    monkeypatch.setattr(blocking.settings, "provider_queue_timeout_seconds", 0.01)
    done = threading.Event()
    first = asyncio.create_task(blocking.run_blocking_provider("nba", "scoreboard", done.wait))
    await asyncio.sleep(0)
    try:
        with recording() as points, pytest.raises(ProviderTimeout):
            await blocking.run_blocking_provider("nba", "live_box_score", done.wait)
        assert only(points) == ("failed", "PROVIDER_TIMEOUT")
    finally:
        done.set()
        await first


async def test_a_read_that_nobody_waits_for_any_more_did_not_fail():
    done = threading.Event()
    with recording() as points:
        read = asyncio.create_task(blocking.run_blocking_provider("nba", "scoreboard", done.wait))
        await asyncio.sleep(0.01)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
    done.set()
    assert only(points)[0] == "refused"
