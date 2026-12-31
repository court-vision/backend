"""
services/measures/round_trips.py: each process's round trip to Postgres and Redis, the
median of its last pings, which core/request_timing.py estimates wire with.
"""

import pytest

from core import request_timing
from core.shared_state import SharedStateUnavailable
from services.measures import round_trips


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(round_trips, "_samples", {b: round_trips.deque(maxlen=round_trips.SAMPLES)
                                                  for b in request_timing.ROUND_TRIP_BUCKETS})
    before = dict(request_timing._round_trips)
    yield
    for bucket in request_timing.ROUND_TRIP_BUCKETS:
        request_timing.set_round_trip(bucket, before.get(bucket))


@pytest.mark.unit
def test_the_round_trip_is_the_median_of_the_last_pings_so_one_slow_ping_moves_nothing():
    for ms in (0.9, 1.1, 1.0, 1.0, 40.0):
        trip = round_trips.note("postgres", ms)

    assert trip == 1.0
    assert request_timing._round_trips["postgres"] == 1.0


@pytest.mark.unit
def test_only_the_last_pings_count():
    for _ in range(round_trips.SAMPLES):
        round_trips.note("redis", 5.0)
    for _ in range(round_trips.SAMPLES):
        trip = round_trips.note("redis", 0.5)

    assert trip == 0.5


@pytest.mark.unit
@pytest.mark.asyncio
async def test_measure_pings_both_and_a_failed_ping_keeps_the_last_estimate(monkeypatch):
    async def postgres():
        return 2.0

    async def redis():
        return 0.7

    monkeypatch.setattr(round_trips, "_ping_postgres", postgres)
    monkeypatch.setattr(round_trips.shared_state, "ping_ms", redis)
    monkeypatch.setattr(round_trips.shared_state, "configured", lambda: True)
    assert await round_trips.measure() == {"postgres": 2.0, "redis": 0.7}

    async def down():
        raise SharedStateUnavailable("down")

    monkeypatch.setattr(round_trips.shared_state, "ping_ms", down)
    assert await round_trips.measure() == {"postgres": 2.0}
    assert request_timing._round_trips["redis"] == 0.7


@pytest.mark.unit
@pytest.mark.asyncio
async def test_without_redis_only_postgres_is_pinged(monkeypatch):
    async def postgres():
        return 1.5

    async def redis():  # pragma: no cover - must not be called
        raise AssertionError("pinged a Redis that is not configured")

    monkeypatch.setattr(round_trips, "_ping_postgres", postgres)
    monkeypatch.setattr(round_trips.shared_state, "ping_ms", redis)
    monkeypatch.setattr(round_trips.shared_state, "configured", lambda: False)
    assert await round_trips.measure() == {"postgres": 1.5}
