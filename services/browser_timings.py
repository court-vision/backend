"""
The browser's own timing of api requests, sent back by the frontend.

Every api answer carries `Server-Timing: cv;desc="<request key>", app;dur=<ms>`
(core/tracing.py). The frontend reads each call's Resource Timing entry, which
has those, and posts what only the browser saw (schemas/timings.py): the new
connection's setup, the trip there and back less the api's own time, and the
wait before the request left. `measure` makes a point of the metric
`browser.trip` of each, and data-platform joins those to the points of
`api.request` by key. The endpoint is public (a beacon carries no token), so
nothing trusts the sender: only a key that we gave out is taken (`ours`), and a key
that was sent already keeps its first timing.
"""

from __future__ import annotations

from metrics_client import metric

from core.request_timing import gave_out
from schemas import timings

TRIPS = metric("browser.trip", "A request's way there and back, without the time that we took ourselves, as the browser saw it",
               unit="ms")


def ours(sent: list[timings.BrowserTiming]) -> list[timings.BrowserTiming]:
    return [timing for timing in sent if gave_out(timing.key)]


def measure(sent: list[timings.BrowserTiming]) -> None:
    for timing in sent:
        TRIPS.ok(value=timing.transit_ms, protocol=timing.protocol, once=timing.key,
                 detail={"key": timing.key, "setup": timing.setup_ms, "queued": timing.queued_ms})
