"""
The browser's own timing of api requests, sent back by the frontend.

Every api answer carries `Server-Timing: cv;desc="<request key>", app;dur=<ms>`
(core/tracing.py). The frontend reads each call's Resource Timing entry, which
has those, and posts what only the browser saw (schemas/timings.py): the new
connection's setup, the trip there and back less the api's own time, and the
wait before the request left. `store` keeps them in ops.browser_timings, where
data-platform joins them to ops.request_timings by key. The endpoint is public
(a beacon carries no token), so nothing trusts the sender: a key matches only a
request the api answered, and a key already stored keeps its first timing.
"""

from __future__ import annotations

from datetime import datetime, timezone

from db.base import db_operation
from db.models.browser_timing import BrowserTiming
from schemas import timings


@db_operation("browser_timings.insert")
def store(sent: list[timings.BrowserTiming]) -> None:
    """Store the timings; a key already stored keeps its first."""
    now = datetime.now(timezone.utc)
    rows = [{"request_key": timing.key, "received_at": now, **timing.model_dump(exclude={"key"})} for timing in sent]
    BrowserTiming.insert_many(rows).on_conflict_ignore().execute()


@db_operation("browser_timings.prune")
def prune(cutoff: datetime) -> int:
    return BrowserTiming.delete().where(BrowserTiming.received_at < cutoff).execute()
