"""
services.optimizer_shadows: failed calls to the features service queued as rows for the dashboard.

`record` runs on the request's thread, so it only queues: it never raises, never waits, keeps rows
Postgres's jsonb will take, and drops rows past its bound rather than grow. `flush` writes the queue in batches.
"""

import asyncio
from collections import deque

import pytest
from structlog.testing import capture_logs

from services import optimizer_shadows as shadows


@pytest.fixture(autouse=True)
def empty(monkeypatch):
    monkeypatch.setattr(shadows, "_rows", deque())
    monkeypatch.setattr(shadows, "_dropped", 0)


@pytest.mark.unit
def test_a_failed_call_is_queued_as_one_row():
    shadows.record("stream_line", error="ReadTimeout", context={"caller": "streaming_line", "league_id": 123},
                   detail={"message": "too slow"})
    [row] = shadows._take(10)
    assert (row["endpoint"], row["outcome"], row["answered"], row["error"]) == \
        ("stream_line", "failed", "rust", "ReadTimeout")
    assert row["context"] == {"caller": "streaming_line", "league_id": 123}
    assert row["detail"] == {"message": "too slow"}
    assert row["at"].tzinfo is not None


@pytest.mark.unit
def test_values_jsonb_refuses_are_kept_out_of_the_row():
    shadows.record("stream_plan", error="ValueError",
                   detail={"value": float("nan"), "lines": [1.5, float("-inf")], "ids": frozenset({4}),
                           "when": object})
    [row] = shadows._take(10)
    assert row["detail"]["value"] is None and row["detail"]["lines"] == [1.5, None]
    assert row["detail"]["ids"] == [4] and isinstance(row["detail"]["when"], str)


@pytest.mark.unit
def test_a_row_that_cannot_be_built_is_logged_and_dropped():
    with capture_logs() as logs:
        shadows.record("stream_plan", error="ReadTimeout", context=5)
    assert len(shadows._rows) == 0
    assert [e["event"] for e in logs] == ["optimizer_shadow_row_failed"]


@pytest.mark.unit
def test_the_queue_drops_rows_past_its_bound_and_says_so(monkeypatch):
    monkeypatch.setattr(shadows, "QUEUE_MAX", 2)
    written = []

    async def write(rows):
        written.extend(rows)
        return len(rows)

    monkeypatch.setattr(shadows, "_write", write)
    for _ in range(5):
        shadows.record("trades_find", error="ReadTimeout")
    with capture_logs() as logs:
        assert asyncio.run(shadows.flush()) == 2
    assert len(written) == 2
    [dropped] = [e for e in logs if e["event"] == "optimizer_shadows_dropped"]
    assert dropped["dropped"] == 3


@pytest.mark.unit
def test_a_flush_writes_the_queue_in_batches(monkeypatch):
    monkeypatch.setattr(shadows, "BATCH", 2)
    batches = []

    async def write(rows):
        batches.append(len(rows))
        return len(rows)

    monkeypatch.setattr(shadows, "_write", write)
    for _ in range(5):
        shadows.record("stream_plan", error="ReadTimeout")
    assert asyncio.run(shadows.flush()) == 5
    assert batches == [2, 2, 1] and len(shadows._rows) == 0
    assert asyncio.run(shadows.flush()) == 0 and batches == [2, 2, 1]   # nothing queued: no write
