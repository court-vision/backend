"""
services.optimizer_shadows against Postgres: migration 0060's table takes the rows `record`
queues, and the prune keeps RETENTION_DAYS of them.
"""

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone

import pytest

from db.models.optimizer_shadow import OptimizerShadow
from services import optimizer_shadows as shadows

pytestmark = pytest.mark.integration


@pytest.fixture
def table(integration_db, monkeypatch):
    monkeypatch.setattr(shadows, "_rows", deque())
    integration_db.execute_sql("TRUNCATE ops.optimizer_shadows RESTART IDENTITY")
    yield
    integration_db.execute_sql("TRUNCATE ops.optimizer_shadows RESTART IDENTITY")


def test_queued_rows_land_in_the_table(table):
    shadows.record("trades_find", error="ReadTimeout", context={"league_id": 1234, "team_id": 7},
                   detail={"message": "too slow", "value": float("nan")})

    assert asyncio.run(shadows.flush()) == 1

    [row] = OptimizerShadow.select()
    assert (row.endpoint, row.outcome, row.answered, row.error) == ("trades_find", "failed", "rust", "ReadTimeout")
    assert (row.python_ms, row.rust_ms, row.service_ms, row.fields) == (None, None, None, [])
    assert row.context == {"league_id": 1234, "team_id": 7}
    assert row.detail == {"message": "too slow", "value": None}


def test_the_table_refuses_an_unknown_outcome(table, integration_db):
    with pytest.raises(Exception):
        with integration_db.atomic():
            OptimizerShadow.insert(at=datetime.now(timezone.utc), endpoint="stream_plan", outcome="maybe").execute()


def test_the_prune_keeps_the_retention_window(table):
    now = datetime.now(timezone.utc)
    for days in (shadows.RETENTION_DAYS + 1, shadows.RETENTION_DAYS - 1, 0):
        OptimizerShadow.insert(at=now - timedelta(days=days), endpoint="stream_plan", outcome="same").execute()

    assert asyncio.run(shadows.prune()) == 1
    assert OptimizerShadow.select().count() == 2
