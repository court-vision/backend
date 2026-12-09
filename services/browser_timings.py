"""
The browser's own timing of api requests, sent back by the frontend.

Every api answer carries `Server-Timing: cv;desc="<request key>", app;dur=<ms>`
(core/tracing.py). The frontend reads each call's Resource Timing entry, which
has those, and posts what only the browser saw: the new connection's setup,
the trip there and back less the api's own time, and the wait before the
request left. `parse` keeps only well-formed entries; `store` keeps them in
ops.browser_timings, where data-platform joins them to ops.request_timings by
key. The endpoint is public (a beacon carries no token), so nothing here
trusts the sender: a key matches only a request the api answered, a number
outside 0 to MAX_MS is dropped, and a key already stored keeps its first
timing.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Optional

from db.base import db_operation
from db.models.browser_timing import BrowserTiming

# Entries per beacon; the frontend sends at most this many at once.
MAX_ENTRIES = 100
# Bytes per beacon: MAX_ENTRIES entries are about 10 KB.
MAX_BYTES = 32_768
# A timing longer than this is a tab put to sleep, not a trip.
MAX_MS = 120_000.0

_KEY = re.compile(r"[0-9a-f]{16}")
_PROTOCOL = re.compile(r"[a-z0-9./-]{1,16}")


def parse(body: bytes) -> list[dict[str, Any]]:
    """The well-formed entries of one beacon, at most MAX_ENTRIES; anything else is dropped."""
    if len(body) > MAX_BYTES:
        return []
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):  # RecursionError: arrays nested past the decoder's depth
        return []
    items = data.get("timings") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    rows: dict[str, dict[str, Any]] = {}
    for item in items[:MAX_ENTRIES]:
        row = _row(item)
        if row is not None:
            rows.setdefault(row["request_key"], row)
    return list(rows.values())


def _row(item: Any) -> Optional[dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    key = item.get("key")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return None
    numbers = {name: _ms(item.get(name)) for name in ("setup_ms", "transit_ms", "queued_ms")}
    if any(value is None for value in numbers.values()):
        return None
    protocol = item.get("protocol")
    if not isinstance(protocol, str) or not _PROTOCOL.fullmatch(protocol):
        protocol = None
    return {"request_key": key, **numbers, "protocol": protocol}


def _ms(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Bounds first: math.isfinite raises OverflowError on an int too large for a float.
    if value < 0 or value > MAX_MS or not math.isfinite(value):
        return None
    return round(float(value), 1)


@db_operation("browser_timings.insert")
def store(rows: list[dict[str, Any]]) -> int:
    """Store the entries; a key already stored keeps its first timing. Returns rows sent."""
    if not rows:
        return 0
    now = datetime.now(timezone.utc)
    BrowserTiming.insert_many([{**row, "received_at": now} for row in rows]).on_conflict_ignore().execute()
    return len(rows)


@db_operation("browser_timings.prune")
def prune(cutoff: datetime) -> int:
    return BrowserTiming.delete().where(BrowserTiming.received_at < cutoff).execute()
