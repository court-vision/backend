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
    shadows.record("stream_plan", "same", python_ms=410.2, rust_ms=38.7, context={"caller": "stream_lanes"},
                   detail={"spots": 2, "python_value": 101.5, "rust_value": float("nan")}, answered=shadows.PYTHON)
    shadows.record("trades_find", "failed", python_ms=900.0, error="ReadTimeout",
                   context={"league_id": 1234, "team_id": 7}, detail={"message": "too slow"})
    shadows.record("stream_line", "skipped", context={"caller": "streaming_line", "window": "6-9"},
                   detail={"queued": 4})

    assert asyncio.run(shadows.flush()) == 3

    rows = list(OptimizerShadow.select().order_by(OptimizerShadow.id))
    assert [(r.endpoint, r.outcome, r.answered) for r in rows] == [
        ("stream_plan", "same", "python"), ("trades_find", "failed", "rust"), ("stream_line", "skipped", "rust")]
    plan, trades, line = rows
    assert (plan.python_ms, plan.rust_ms, plan.service_ms, plan.fields) == (410.2, 38.7, None, [])
    assert plan.detail == {"spots": 2, "python_value": 101.5, "rust_value": None}
    assert (trades.error, trades.context, trades.detail) == ("ReadTimeout", {"league_id": 1234, "team_id": 7},
                                                            {"message": "too slow"})
    assert line.context["window"] == "6-9" and line.python_ms is None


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
