"""Single-flight: identical calls that run at the same time share one execution.

One Week open fires about 11 reads at once, and several of them ask ESPN the same thing. Each took one of the
process's few slots at ESPN, so the burst queued for them. `InFlight` lets concurrent identical calls share one
execution; the provider layer keys it on everything that makes two reads the same read (services/leagues/providers/http.py).

Rules:

- **In flight only, never a cache.** A caller joins an execution that is still running. The entry leaves the map
  inside the execution itself, before its result is published, so a call made after another one finished always runs
  again.
- **Young only, when `joinable_s` says so.** A caller joins an execution that began at most that long ago, and starts
  one of its own beside an older one. The reads of a page start together, so a quarter of a second is plenty, and
  nobody is handed what a provider said long before they asked: not after a move of theirs, and not the second try
  of a read that has been failing.
- **Shielded.** The shared execution runs in its own task. A caller that gives up (cancelled, timed out) leaves the
  others waiting on it; only when the last waiter has gone is the execution itself cancelled, as a lone caller's
  would be.
- **One process.** Each process shares its own reads. What is kept between requests goes by the league's mark
  (services/leagues/league_reader.py), never by this.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, Awaitable, Callable, Hashable, Optional, TypeVar

from cv_core.logging import get_logger

log = get_logger("inflight")

T = TypeVar("T")


@dataclass(eq=False)
class _Flight:
    started_at: float
    task: Optional[asyncio.Task] = None
    waiters: int = 0
    joined: int = 0


class InFlight:
    """Concurrent `run` calls with an equal key share one execution of `call`.

    Every waiter receives the execution's own return value (callers that might
    mutate it must share something immutable, as the provider layer shares the
    httpx.Response and parses it per caller) or the same exception.
    """

    def __init__(self, name: str, *, joinable_s: float = float("inf")):
        self.name = name
        self._joinable_s = joinable_s
        self._event = f"{name}_coalesced"
        self._flights: dict[Hashable, _Flight] = {}
        self.started = 0
        self.coalesced = 0

    async def run(
        self,
        key: Hashable,
        call: Callable[[], Awaitable[T]],
        *,
        log_fields: Optional[dict[str, Any]] = None,
        on_join: Optional[Callable[[], None]] = None,
    ) -> T:
        """`call`'s result, or that of an equal call already running. `on_join`
        runs, in the caller's context, when this caller joins one."""
        flight = self._flights.get(key)
        # A flight stranded on another event loop (a finished test's) can never
        # finish on this one; it is replaced, never joined.
        if (flight is not None and flight.task is not None and not flight.task.done()
                and flight.task.get_loop() is asyncio.get_running_loop()
                and time.perf_counter() - flight.started_at <= self._joinable_s):
            flight.joined += 1
            self.coalesced += 1
            task = flight.task
            if on_join is not None:
                on_join()
        else:
            flight = _Flight(time.perf_counter())
            self._flights[key] = flight
            task = flight.task = asyncio.create_task(self._fly(key, flight, call, log_fields or {}))  # noqa: TID251 its callers all wait for it, and it stops when the last one leaves
            task.add_done_callback(partial(self._landed, key, flight))
            self.started += 1
        flight.waiters += 1
        try:
            # Shielded: this caller being cancelled must not cancel the shared call.
            return await asyncio.shield(task)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not task.done():
                # Only a cancelled caller leaves before the call is done, and this was
                # the last one: nobody wants the result, so stop the call as a lone
                # caller's cancellation always did. It leaves the map first, so a
                # caller arriving now starts afresh instead of joining a cancellation.
                self._forget(key, flight)
                task.cancel()

    async def _fly(self, key: Hashable, flight: _Flight, call: Callable[[], Awaitable[T]],
                   log_fields: dict[str, Any]) -> T:
        try:
            return await call()
        finally:
            # Out of the map before the result is published: a caller arriving
            # after this point starts a new call rather than reading a finished one.
            self._forget(key, flight)
            if flight.joined:
                log.info(self._event, joined=flight.joined,
                         elapsed_ms=round((time.perf_counter() - flight.started_at) * 1000), **log_fields)

    def _landed(self, key: Hashable, flight: _Flight, task: asyncio.Task) -> None:
        # A task cancelled before it first ran never enters `_fly`'s finally.
        self._forget(key, flight)
        if not task.cancelled():
            # Mark a failure as retrieved even when every waiter has already gone,
            # so asyncio does not log it as never retrieved; waiters still see it.
            task.exception()

    def _forget(self, key: Hashable, flight: _Flight) -> None:
        # By identity: a newer one may hold the key by now, and this one
        # landing must not take that one out of the map.
        if self._flights.get(key) is flight:
            del self._flights[key]

    def stats(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "in_flight": len(self._flights),
            "started": self.started,
            "coalesced": self.coalesced,
        }
