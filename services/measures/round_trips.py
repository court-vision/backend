"""
How long one round trip to Postgres and to Redis takes from this process.

Every EVERY_S this sends each the smallest command it answers (`SELECT 1`,
`PING`) and keeps the median of the last SAMPLES, so one slow ping (a pause,
a busy server) moves nothing. core/request_timing.py counts that much of
each query and command as time on our own wire: an estimate, since neither
server says when its packets arrived. Per process, like the connections it
measures. Started by main.py's lifespan when request timings are on.
"""

from __future__ import annotations

import asyncio
import statistics
import time
from collections import deque
from typing import Optional

from core import shared_state
from cv_core.logging import get_logger
from core.request_timing import ROUND_TRIP_BUCKETS, set_round_trip
from db.base import db, db_operation

EVERY_S = 60
SAMPLES = 10

log = get_logger("round_trips")

_samples: dict[str, deque[float]] = {bucket: deque(maxlen=SAMPLES) for bucket in ROUND_TRIP_BUCKETS}


def note(bucket: str, ms: float) -> float:
    """Keep one ping and return the bucket's round trip now (the median of the last SAMPLES)."""
    samples = _samples[bucket]
    samples.append(ms)
    trip = round(statistics.median(samples), 2)
    set_round_trip(bucket, trip)
    return trip


@db_operation("round_trip.postgres")
def _ping_postgres() -> float:
    """One `SELECT 1`, timed from the query going out to its row read: no slot or checkout."""
    started = time.perf_counter()
    db.execute_sql("SELECT 1").fetchone()
    return (time.perf_counter() - started) * 1000


async def measure() -> dict[str, Optional[float]]:
    """Ping each once; a ping that fails keeps the last estimate."""
    trips: dict[str, Optional[float]] = {}
    try:
        trips["postgres"] = note("postgres", await _ping_postgres())
    except Exception as exc:
        log.debug("round_trip_failed", bucket="postgres", error=type(exc).__name__)
    if shared_state.configured():
        try:
            trips["redis"] = note("redis", await shared_state.ping_ms())
        except Exception as exc:
            log.debug("round_trip_failed", bucket="redis", error=type(exc).__name__)
    return trips


async def keep_measuring() -> None:
    """Measure now and every EVERY_S, until cancelled."""
    while True:
        await measure()
        await asyncio.sleep(EVERY_S)  # noqa: TID251 a loop that nothing ends yet: how far away Postgres and Redis are, once a minute
