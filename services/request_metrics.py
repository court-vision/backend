"""What we measure about the requests the api answers: how long each took and where the time went, who used the app that
day, and which desk they were on.

core/tracing.py hands every finished request to `finished`. Turning its spans into numbers is work for the processor
(core/request_timing.summarize), so it is done on a thread of its own, one request after another, and never on the event
loop. That thread starts with the first request, so not before the worker processes are forked (serve.py).

A point holds a person's id for the 30 days that points are kept. The daily totals, which are kept for good, hold how many
people there were and never who: `once` has the proxy count somebody once a day, whichever process of ours says so.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Mapping, Optional

from metrics_client import metric
from metrics_client.asgi import answered
from opentelemetry.sdk.trace import ReadableSpan

from core import tracing
from core.request_timing import DESK_ATTR, USER_ATTR, WHO_ATTR, summarize
from core.settings import settings
from cv_core.logging import get_logger

SERVICE = "backend"
# Requests that may wait for the thread. It is behind by this many only when something is wrong.
MOST_WAITING = 2000

PEOPLE = metric("person.seen", "Somebody who used the app that day, counted once", subject="who")
DESKS = metric("desk.used", "Somebody who used a desk that day, counted once for each desk", subject="desk")

log = get_logger("request_metrics")

_thread: Optional[ThreadPoolExecutor] = None
_room = threading.BoundedSemaphore(MOST_WAITING)
# Who was said to be here today, and where, so that a busy evening doesn't say it a thousand times. Only `_thread` touches it.
_said_on: Optional[date] = None
_said: set[tuple[str, ...]] = set()


def start() -> None:
    global _thread
    if _thread is None:
        _thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="request-metrics")


def stop() -> None:
    """Waits for the requests that are left. Call it before `metrics_client.stop`, which sends their points."""
    global _thread
    thread, _thread = _thread, None
    if thread is not None:
        thread.shutdown(wait=True)


def finished(server: ReadableSpan, spans: list[ReadableSpan]) -> None:
    """One request, as its spans. Returns at once and never raises."""
    thread = _thread
    if thread is None:
        return
    if not _room.acquire(blocking=False):
        log.warning("request_not_measured", waiting=MOST_WAITING)
        return
    try:
        thread.submit(_measure, server, spans)
    except RuntimeError:        # it stopped just now
        _room.release()


def _measure(server: ReadableSpan, spans: list[ReadableSpan]) -> None:
    try:
        measure(server, spans)
    except Exception:
        log.exception("request_not_measured", span=server.name)
    finally:
        _room.release()


def measure(server: ReadableSpan, spans: list[ReadableSpan]) -> None:
    row = summarize(server, spans, service=SERVICE, version=settings.version, keep_trace_id=tracing.exporting())
    if row is None:
        return
    attributes = server.attributes or {}
    who, user, desk = (_word(attributes, name) for name in (WHO_ATTR, USER_ATTR, DESK_ATTR))
    detail = {name: row[name] for name in ("parts", "calls", "network", "new_connections", "wire", "trace_id", "version")
              if row[name] is not None}
    answered(row["method"], row["route"], row["status_code"], row["duration_ms"], at=row["started_at"],
             detail={**detail, "key": row["request_key"]}, who=who, user=user, desk=desk)
    if who and user:
        _seen(row["started_at"], who, user, desk)


def _word(attributes: Mapping[str, Any], name: str) -> Optional[str]:
    value = attributes.get(name)
    return None if value is None else str(value)


def _seen(at: Any, who: str, user: str, desk: Optional[str]) -> None:
    global _said_on
    day = at.date()     # in UTC, as the proxy counts days
    if day != _said_on:
        _said_on = day
        _said.clear()
    if (user,) not in _said:
        _said.add((user,))
        PEOPLE.ok(at=at, who=who, user=user, once=user)
    if desk and (user, desk) not in _said:
        _said.add((user, desk))
        # The daily totals know the desk and not who, so a guest's is a desk of its own: "week guest"
        DESKS.ok(at=at, desk=f"{desk} guest" if who == "guest" else desk, user=user, once=f"{user} {desk}")
