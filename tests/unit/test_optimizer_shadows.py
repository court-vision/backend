"""
services.optimizer_shadows: the Rust shadow's comparisons queued as rows for the dashboard.

`record` runs on the shadow thread (or a request's, for a skip), so it only queues: it never
raises, never waits, keeps rows Postgres's jsonb will take, and drops rows past its bound rather
than grow. `flush` writes the queue in batches.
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
def test_a_comparison_is_queued_as_one_row():
    shadows.record("stream_line", "mismatch", fields=("base",), python_ms=80.04, rust_ms=12.36, service_ms=9.0,
                   context={"caller": "streaming_line", "league_id": 123}, detail={"mismatched": [1], "solves": 9})
    [row] = shadows._take(10)
    assert (row["endpoint"], row["outcome"], row["answered"], row["fields"]) == \
        ("stream_line", "mismatch", "rust", ["base"])                  # the service answers since step 7c
    assert (row["python_ms"], row["rust_ms"], row["service_ms"], row["error"]) == (80.0, 12.4, 9.0, None)
    assert row["context"] == {"caller": "streaming_line", "league_id": 123}
    assert row["detail"] == {"mismatched": [1], "solves": 9}
    assert row["at"].tzinfo is not None


@pytest.mark.unit
def test_values_jsonb_refuses_are_kept_out_of_the_row():
    shadows.record("stream_plan", "same", python_ms=float("nan"), rust_ms=float("inf"),
                   detail={"python_value": float("nan"), "lines": [1.5, float("-inf")], "ids": frozenset({4}),
                           "when": object})
    [row] = shadows._take(10)
    assert (row["python_ms"], row["rust_ms"]) == (None, None)
    assert row["detail"]["python_value"] is None and row["detail"]["lines"] == [1.5, None]
    assert row["detail"]["ids"] == [4] and isinstance(row["detail"]["when"], str)


@pytest.mark.unit
def test_a_row_that_is_not_a_shadow_row_is_logged_and_dropped():
    with capture_logs() as logs:
        shadows.record("stream_plan", "maybe")
        shadows.record("stream_plan", "same", answered="go")
    assert shadows.queued() == 0
    assert [e["event"] for e in logs] == ["optimizer_shadow_row_failed"] * 2


@pytest.mark.unit
def test_the_queue_drops_rows_past_its_bound_and_says_so(monkeypatch):
    monkeypatch.setattr(shadows, "QUEUE_MAX", 2)
    written = []

    async def write(rows):
        written.extend(rows)
        return len(rows)

    monkeypatch.setattr(shadows, "_write", write)
    for _ in range(5):
        shadows.record("trades_find", "skipped")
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
        shadows.record("stream_plan", "same")
    assert asyncio.run(shadows.flush()) == 5
    assert batches == [2, 2, 1] and shadows.queued() == 0
    assert asyncio.run(shadows.flush()) == 0 and batches == [2, 2, 1]   # nothing queued: no write
