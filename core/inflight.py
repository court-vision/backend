"""Single-flight for identical in-flight reads, fenced by a write epoch every process sees.

One Week open fires about 11 ESPN reads at once. Three of them are the same full
league read (/matchups/week, /live and /current each value the same matchup)
and two are the same roster read (/lineup and /actions). Each took a slot of the
process-wide ESPN cap of 8, so the burst queued 130-220 ms for a slot.
`InFlight` lets concurrent identical
calls share one execution; the provider layer keys it on everything that makes
two reads the same read (services/leagues/providers/http.py).

Rules:

- **In flight only, never a cache.** A caller joins an execution that is still
  running. The entry leaves the map inside the execution itself, before its
  result is published, so a call made after another one finished always runs
  again.
- **Fenced by writes.** `provider_write()` brackets every provider write and
  bumps the epoch when the write starts and again when it ends, failures
  included. Callers put `write_epoch()` in the key, so a read joins only an
  execution that started in the same epoch: the verify re-read after a lineup
  move, and the board the client refetches after it, never receive a response
  that began before the write finished (in any process: see Across processes).
- **Shielded.** The shared execution runs in its own task. A caller that gives
  up (cancelled, timed out) leaves the others waiting on it; only when the last
  waiter has gone is the execution itself cancelled, which is what a lone
  caller's cancellation did before coalescing.
- **Sealable.** An execution can close itself to new callers (`seal`, handed to
  the call) and still answer the ones already waiting. The provider layer seals
  a read before retrying it, so a caller arriving after a failed attempt sends
  its own request with its own two attempts instead of inheriting the last one.
- **Across processes.** Each process coalesces its own reads, and the fence
  reaches the others through Redis (core/shared_state.py): a write bumps a
  shared counter as it starts and again before its response returns, and every
  internal request reads that counter before it runs (`WriteFenceMiddleware`).
  A process that sees the counter has moved bumps its own epoch, so a desk's
  refetch after a move it sent through another process never joins, or is
  handed (services/leagues/matchup_hold.py, the team overview's kept rows), a read that
  began before the move. A request that began before the move may still share
  one, as it would have in one process. When Redis can't be read, the request
  counts as a write (nothing begun before it is shared), and a write Redis
  couldn't be told of is announced by this process's next request that reaches
  it, so nothing kept from before the write outlives the outage. Without Redis (local
  development, tests) the fence is this process's alone, as it always was.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Any, AsyncIterator, Awaitable, Callable, Hashable, Optional, TypeVar

from starlette.types import ASGIApp, Receive, Scope, Send

from core import shared_state
from cv_core.logging import get_logger

log = get_logger("inflight")

T = TypeVar("T")
# Handed to the shared call: closes the execution to new callers (InFlight).
Seal = Callable[[], None]

_write_epoch = 0
# When this process last learned of a write; what was written before it started, it can't know.
_learned_at = datetime.now(timezone.utc)
# The shared counter (core/shared_state.py) as this process last saw it.
_shared_seen = 0
# The epoch as it was when Redis last couldn't be told of a write; 0 once it has been.
_untold = 0
SHARED_WRITES = "provider-writes"
# The requests whose reads the fence covers: every user and job route. The public
# routes read no league with a user's credentials.
FENCED_PREFIX = "/v1/internal/"


def write_epoch() -> int:
    """The current write epoch; part of every coalescing key."""
    return _write_epoch


def last_write() -> datetime:
    """When this process last learned of a write to a provider, never before the write itself: what a provider was
    asked after that has every write in it that a request running now may have to show."""
    return _learned_at


def write_stamp() -> str:
    """The provider writes seen so far, as every process reads them: the mark on something kept
    where another process may take it up (services/desks/week_hold.py). `write_epoch` counts this
    process's own bumps, so it means nothing to another one; this is the shared counter, or the
    epoch when there is no Redis and so no other process, or while the counter lacks a write made here."""
    return f"shared:{_shared_seen}" if shared_state.configured() and not _untold else f"own:{_write_epoch}"


def _bump_write_epoch() -> None:
    global _write_epoch, _learned_at
    _write_epoch += 1
    _learned_at = datetime.now(timezone.utc)


def _saw_shared(value: int) -> None:
    """Count the writes another process made since this one last looked.

    Any change counts, not only a rise: a counter Redis lost (evicted, restarted
    without persistence, restored from an older snapshot) starts again below what
    this process saw, and every write after that must still fence. The cost of
    counting a change that was no write (two answers read out of order) is one
    missed coalesce.
    """
    global _shared_seen
    if value != _shared_seen:
        _shared_seen = value
        _bump_write_epoch()


async def observe_shared_writes() -> None:
    """Catch this process's epoch up with every process's writes (before a request runs), and tell
    the others of one made here that Redis couldn't be told of then.

    Redis that can't be read counts as a write: nothing begun before this request
    is shared with it, at the cost of a coalesce or a kept read.
    """
    if not shared_state.configured():
        return
    try:
        if _untold:
            await _tell()
        else:
            _saw_shared(await shared_state.read_counter(SHARED_WRITES))
    except shared_state.SharedStateUnavailable:
        _bump_write_epoch()


async def _tell() -> None:
    """Move the shared counter on: every write made here so far is behind it."""
    global _untold
    upto = _write_epoch
    _saw_shared(await shared_state.bump_counter(SHARED_WRITES))
    if _untold <= upto:
        _untold = 0


async def _announce_write() -> None:
    global _untold
    if not shared_state.configured():
        return
    try:
        await _tell()
    except shared_state.SharedStateUnavailable:
        # Logged by shared_state. This process is fenced; another one learns of the write once
        # Redis is back, from the next request here (`observe_shared_writes`).
        _untold = _write_epoch


@asynccontextmanager
async def provider_write() -> AsyncIterator[None]:
    """Bracket one provider write so no read can join across it, in any process.

    The bump at the start keeps reads that begin during the write from joining
    one that began before it; the bump at the end (in `finally`, so a failed or
    cancelled write counts too) keeps every read issued after the write
    returned from joining one that began while it was still running. Each bump
    is this process's at once, and every other process's once the shared
    counter has moved (awaited here, so before the write's response returns).
    """
    _bump_write_epoch()
    await _announce_write()
    try:
        yield
    finally:
        _bump_write_epoch()
        # Shielded: a cancelled write still tells the other processes it happened.
        await asyncio.shield(_announce_write())


class WriteFenceMiddleware:
    """Reads the shared write counter before each internal request runs (`observe_shared_writes`)."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith(FENCED_PREFIX):
            await observe_shared_writes()
        await self.app(scope, receive, send)


@dataclass(eq=False)
class _Flight:
    started_at: float = field(default_factory=time.perf_counter)
    task: Optional[asyncio.Task] = None
    waiters: int = 0
    joined: int = 0


class InFlight:
    """Concurrent `run` calls with an equal key share one execution of `call`.

    Every waiter receives the execution's own return value (callers that might
    mutate it must share something immutable, as the provider layer shares the
    httpx.Response and parses it per caller) or the same exception.

    `call` is handed `seal`: calling it takes the execution out of the map, so
    later callers with the key start a new one while the current waiters keep
    waiting on this one.
    """

    def __init__(self, name: str):
        self.name = name
        self._event = f"{name}_coalesced"
        self._flights: dict[Hashable, _Flight] = {}
        self.started = 0
        self.coalesced = 0

    async def run(
        self,
        key: Hashable,
        call: Callable[[Seal], Awaitable[T]],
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
                and flight.task.get_loop() is asyncio.get_running_loop()):
            flight.joined += 1
            self.coalesced += 1
            task = flight.task
            if on_join is not None:
                on_join()
        else:
            flight = _Flight()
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

    async def _fly(self, key: Hashable, flight: _Flight, call: Callable[[Seal], Awaitable[T]],
                   log_fields: dict[str, Any]) -> T:
        try:
            return await call(partial(self._forget, key, flight))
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
        # By identity: once a flight is sealed, a newer one may hold its key, and
        # the sealed one landing must not take that one out of the map.
        if self._flights.get(key) is flight:
            del self._flights[key]

    def stats(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "in_flight": len(self._flights),
            "started": self.started,
            "coalesced": self.coalesced,
        }
