"""
Writes what came of each call to the Rust service that is a row for the dashboard to
ops.optimizer_shadows.

Every question the features service answers (services/optimizer_client.py,
services/fantasy_client.py): a call that fails is a `failed` row (`optimizer_answer_failed`).
Since "Facts in Python, processing in Rust" step 7c nothing answers it in Python, so its
`answered` column says rust (the service's answer, its error here, is the one the user got;
python on the rows from before), and since step 7d nothing is compared in shadow any more (the
price reader's `engine_lines` rows stopped). Each row is handed to `record`, which only puts it
on a bounded queue: it runs on the request's thread, and must never wait on the database.
`keep_writing()` (started by main.py's lifespan) inserts what is queued every FLUSH_SECONDS
through the DB runtime, and once an hour deletes rows older than RETENTION_DAYS. The
data-platform dashboard's Latency page reads the table.

A failed write loses its rows, never touches an answer, and the queue drops new rows rather
than grow while the database is away: like the request timings, the table is a record of the
shadow for a person to read, the logs stay the full account.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence

from cv_core.logging import get_logger
from core.settings import settings
from db.base import db_operation
from db.models.optimizer_shadow import OptimizerShadow

OUTCOMES = frozenset({"same", "tie", "mismatch", "failed", "skipped"})
# Whose answer the user got: the features service's since step 7c (its error, on a failed row);
# python on the rows from before, while a Python twin answered.
PYTHON, RUST = "python", "rust"

FLUSH_SECONDS = 10.0
# The dashboard's longest window is 30 days.
RETENTION_DAYS = 30
PRUNE_EVERY_S = 3600
# A busy minute is a few dozen comparisons; this is hours of them while the database is away.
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


def _ms(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    value = float(value)
    return round(value, 1) if math.isfinite(value) else None


def record(endpoint: str, outcome: str, *, fields: Sequence[str] = (), python_ms: Optional[float] = None,
           rust_ms: Optional[float] = None, service_ms: Optional[float] = None, error: Optional[str] = None,
           context: Optional[Mapping[str, Any]] = None, detail: Optional[Mapping[str, Any]] = None,
           answered: str = RUST) -> None:
    """Queue one comparison's row. Never raises and never waits: a row it can't keep is dropped."""
    global _dropped
    try:
        if outcome not in OUTCOMES or answered not in (PYTHON, RUST):
            raise ValueError(f"not a shadow row: outcome={outcome!r} answered={answered!r}")
        row = {
            "at": datetime.now(timezone.utc),
            "endpoint": str(endpoint),
            "outcome": outcome,
            "answered": answered,
            "fields": [str(f) for f in fields],
            "python_ms": _ms(python_ms),
            "rust_ms": _ms(rust_ms),
            "service_ms": _ms(service_ms),
            "error": error,
            "context": _json(dict(context or {})),
            "detail": _json(dict(detail or {})),
            "version": settings.version,
        }
    except Exception:
        log.exception("optimizer_shadow_row_failed", endpoint=endpoint, outcome=outcome)
        return
    with _lock:
        if len(_rows) >= QUEUE_MAX:
            _dropped += 1
            return
        _rows.append(row)


def queued() -> int:
    return len(_rows)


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
        await asyncio.sleep(FLUSH_SECONDS)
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
