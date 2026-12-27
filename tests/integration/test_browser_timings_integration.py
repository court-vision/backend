"""
services.browser_timings against Postgres: migration 0065's table keeps the first
timing sent for each request key, and the prune drops timings past retention.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from db.models.browser_timing import BrowserTiming
from schemas import timings
from services import browser_timings

pytestmark = pytest.mark.integration


@pytest.fixture
def table(integration_db):
    integration_db.execute_sql("TRUNCATE ops.browser_timings")
    yield
    integration_db.execute_sql("TRUNCATE ops.browser_timings")


def _sent(key, transit):
    return timings.BrowserTiming(key=key, setup_ms=0.0, transit_ms=transit, queued_ms=1.0, protocol="h2")


def test_a_key_keeps_its_first_timing(table):
    asyncio.run(browser_timings.store([_sent("00000000000000a1", 61.0), _sent("00000000000000a2", 0.0),
                                       _sent("00000000000000a1", 7.0)]))
    asyncio.run(browser_timings.store([_sent("00000000000000a1", 999.0)]))

    rows = {r.request_key: r for r in BrowserTiming.select()}
    assert set(rows) == {"00000000000000a1", "00000000000000a2"}
    assert rows["00000000000000a1"].transit_ms == 61.0 and rows["00000000000000a1"].protocol == "h2"
    assert rows["00000000000000a2"].received_at is not None


def test_the_prune_drops_timings_past_the_cutoff(table):
    asyncio.run(browser_timings.store([_sent("00000000000000b1", 50.0)]))
    BrowserTiming.update(received_at=datetime.now(timezone.utc) - timedelta(days=30)).execute()
    asyncio.run(browser_timings.store([_sent("00000000000000b2", 50.0)]))

    assert asyncio.run(browser_timings.prune(datetime.now(timezone.utc) - timedelta(days=7))) == 1
    assert [r.request_key for r in BrowserTiming.select()] == ["00000000000000b2"]
