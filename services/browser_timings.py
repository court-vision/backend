"""
The browser's own timing of api requests, sent back by the frontend.

Every api answer carries `Server-Timing: cv;desc="<request key>", route;desc="<mark> <method> <route>", app;dur=<ms>`
(core/tracing.py). The frontend reads each call's Resource Timing entry, which
has those, and posts what only the browser saw (schemas/timings.py): the new
connection's setup, the trip there and back less the api's own time, and the
wait before the request left. `measure` makes a point of the metric
`browser.trip` of each, whose subject is the request's route, like the subject of
its `api.request`. The endpoint is public (a beacon carries no token), so nothing
trusts the sender: only a key that we gave out is taken (`ours`), a route only when we
said it with that key, and a key that was sent already keeps its first timing.
"""

from __future__ import annotations

from metrics_client import metric

from core.request_timing import gave_out, route_of
from schemas import timings

TRIPS = metric("browser.trip", "A request's way there and back, without the time that we took ourselves, as the browser saw it",
               subject="route", unit="ms")


def ours(sent: list[timings.BrowserTiming]) -> list[timings.BrowserTiming]:
    return [timing for timing in sent if gave_out(timing.key)]


def measure(sent: list[timings.BrowserTiming]) -> None:
    for timing in sent:
        trip = {"setup": timing.setup_ms, "transit": timing.transit_ms, "queued": timing.queued_ms}
        # Out of `trip`, the key and the two times are for the Latency page of data-platform until it reads by route
        TRIPS.ok(value=timing.transit_ms, route=route_of(timing.key, timing.route or "") or "", protocol=timing.protocol, once=timing.key,
                 detail={"key": timing.key, "setup": timing.setup_ms, "queued": timing.queued_ms, "trip": trip})
