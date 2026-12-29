"""
Writes what came of each call to the Rust service that is a row for the dashboard to
ops.optimizer_shadows.

Every question the features service answers (services/optimizer_client.py,
services/fantasy_client.py): a call that fails is a `failed` row (`optimizer_answer_failed`), its
`answered` column rust (the service's error is what the user got). Older rows compared the
service with its Python twin ("Facts in Python, processing in Rust", before step 7d). Each row
is handed to `record`, which only puts it on a bounded queue: it runs on the request's thread,
and must never wait on the database.
`keep_writing()` (started by main.py's lifespan) inserts what is queued every FLUSH_SECONDS
through the DB runtime, and once an hour deletes rows older than RETENTION_DAYS. The
data-platform dashboard's Latency page reads the table.

A failed write loses its rows, never touches an answer, and the queue drops new rows rather
than grow while the database is away: like the request timings, the table is a record of
failed calls for a person to read, the logs stay the full account.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from cv_core.logging import get_logger
from core.settings import settings
from db.base import db_operation
from db.models.optimizer_shadow import OptimizerShadow

FLUSH_SECONDS = 10.0
# The dashboard's longest window is 30 days.
RETENTION_DAYS = 30
PRUNE_EVERY_S = 3600
# A busy minute is a few dozen calls; this is hours of them while the database is away.
QUEUE_MAX = 2000
BATCH = 500

log = get_logger("optimizer_shadows")

_rows: deque[dict[str, Any]] = deque()
_lock = threading.Lock()
_dropped = 0


def _json(value: Any) -> Any:
    """`value` as JSON Postgres takes: NaN and infinities become null (jsonb refuses them), any
    other odd value its text, so one row can't fail its batch's insert."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json(v) for v in value]
    return str(value)


def record(endpoint: str, *, error: str, context: Optional[Mapping[str, Any]] = None,
           detail: Optional[Mapping[str, Any]] = None) -> None:
    """Queue one failed call's row. Never raises and never waits: a row it can't keep is dropped."""
    global _dropped
    try:
        row = {
            "at": datetime.now(timezone.utc),
            "endpoint": str(endpoint),
            "outcome": "failed",
            "answered": "rust",
            "error": error,
            "context": _json(dict(context or {})),
            "detail": _json(dict(detail or {})),
            "version": settings.version,
        }
    except Exception:
        log.exception("optimizer_shadow_row_failed", endpoint=endpoint)
        return
    with _lock:
        if len(_rows) >= QUEUE_MAX:
            _dropped += 1
            return
        _rows.append(row)


def _take(limit: int) -> list[dict[str, Any]]:
    with _lock:
        return [_rows.popleft() for _ in range(min(limit, len(_rows)))]


def _take_dropped() -> int:
    global _dropped
    with _lock:
        dropped, _dropped = _dropped, 0
        return dropped


@db_operation("optimizer_shadows.insert")
def _write(rows: list[dict[str, Any]]) -> int:
    OptimizerShadow.insert_many(rows).execute()
    return len(rows)


@db_operation("optimizer_shadows.prune")
def _prune(cutoff: datetime) -> int:
    return OptimizerShadow.delete().where(OptimizerShadow.at < cutoff).execute()


async def flush() -> int:
    """Write everything queued now, a batch at a time. Returns the rows written."""
    written = 0
    while True:
        rows = _take(BATCH)
        if not rows:
            break
        written += await _write(rows)
        if len(rows) < BATCH:
            break
    dropped = _take_dropped()
    if dropped:
        log.warning("optimizer_shadows_dropped", dropped=dropped, queue_max=QUEUE_MAX)
    return written


async def prune() -> int:
    return await _prune(datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS))


async def keep_writing() -> None:
    """Flush on an interval and prune hourly, until cancelled. A failure is logged and the next
    interval tries again; a write that failed loses its batch."""
    next_prune = time.monotonic()
    while True:
        await asyncio.sleep(FLUSH_SECONDS)  # noqa: TID251 goes with the old timing tables
        try:
            await flush()
        except Exception as exc:
            log.warning("optimizer_shadows_write_failed", error=type(exc).__name__)
        if time.monotonic() >= next_prune:
            next_prune = time.monotonic() + PRUNE_EVERY_S
            try:
                deleted = await prune()
                if deleted:
                    log.info("optimizer_shadows_pruned", deleted=deleted, retention_days=RETENTION_DAYS)
            except Exception as exc:
                log.warning("optimizer_shadows_prune_failed", error=type(exc).__name__)
