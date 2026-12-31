"""
What the API's worker processes must agree on, kept in Redis.

The API can run as several uvicorn processes (API_WORKERS, serve.py). Most of
its in-memory state is fine per process: caches with a TTL, in-flight
coalescing, gates. Three things are not, and ask Redis here:

- **The write fence** (core/inflight.py): a roster write in one process must
  fence the reads and the kept reads in every other one.
- **The late-scratch lock** (services/moves/late_scratch_service.py): one team's
  count-and-write at a time, so two changes can't both pass the daily cap.
- **The check-in leader** (services/dime/checkins.py): check-ins started together
  wait for the first one to cache Dime's prompt prefix, across processes.

One more is only cheaper shared, never wrong per process: **kept values**
(`read_kept`, `keep`, `forget`), such as a league projection one process made
for the Home page (services/desks/team_overview_service.py), so another doesn't spend
a second making it again. The terminal's plans are kept the same way, so the
send of one reaches whichever process made it (services/desks/week_desk.py).

It is the Redis the rate limits already share (REDIS_URL). Without one (local
development, tests) nothing here is configured and each caller keeps its own
process-local state, exactly as before.

Redis must never slow a request or fail one:

- Every command is bounded by COMMAND_TIMEOUT_S.
- A failed command raises `SharedStateUnavailable`, and Redis is then left alone
  for DOWN_SECONDS: callers get that answer at once and take their fallback,
  each the safe side of what it guards (the fence treats it as a write, so
  nothing begun before it is shared; the lock falls back to this process's).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable, Optional, TypeVar
from urllib.parse import urlsplit

from cv_core.logging import get_logger
from core.settings import settings
from core.tracing import timed

log = get_logger("shared_state")

T = TypeVar("T")

# A command answers in about a millisecond over Railway's private network.
COMMAND_TIMEOUT_S = 0.3
# The first connection (TCP and AUTH), made at startup.
CONNECT_TIMEOUT_S = 1.0
# How long Redis is left alone after a command failed.
DOWN_SECONDS = 5.0

REDIS_SCHEMES = frozenset({"redis", "rediss", "unix"})

# Deletes the lock only while it is still the caller's: one that expired and was
# taken by another holder is left alone.
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


# Increments a counter, first creating a missing one at ARGV[1] (`_counter_start`): a counter
# Redis lost and made again starts far from any value it held before, so a process comparing
# what it reads with what it last saw (core/inflight.py) can't take the new one for the old.
_BUMP = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    redis.call('SET', KEYS[1], ARGV[1])
end
return redis.call('INCR', KEYS[1])
"""


class SharedStateUnavailable(Exception):
    """Redis is not configured, or could not be asked just now."""


class LockBusy(Exception):
    """Another holder kept the lock past the wait."""


_client: Any = None             # redis.asyncio.Redis once started
_down_until = 0.0               # monotonic seconds


def configured() -> bool:
    return _client is not None


def key(*parts: object) -> str:
    """A key of this environment's: `cv:<environment>:<parts>`."""
    return ":".join(("cv", settings.environment, *(str(p) for p in parts)))


async def start_shared_state() -> None:
    """Connect at startup when Redis is configured. Never fails a startup: a Redis
    that can't be reached is tried again on the next command."""
    global _client, _down_until
    if _client is not None or settings.rate_limit_storage_uri is None:
        return
    url = settings.rate_limit_storage_uri.get_secret_value()
    if urlsplit(url).scheme not in REDIS_SCHEMES:
        log.warning("shared_state_not_redis", scheme=urlsplit(url).scheme)
        return
    import redis.asyncio as aioredis

    _client = aioredis.from_url(
        url,
        decode_responses=True,
        socket_timeout=COMMAND_TIMEOUT_S,
        socket_connect_timeout=CONNECT_TIMEOUT_S,
    )
    _down_until = 0.0
    try:
        await asyncio.wait_for(_client.ping(), CONNECT_TIMEOUT_S * 2)
        log.info("shared_state_started", workers=settings.api_workers)
    except Exception as exc:
        log.warning("shared_state_unreachable_at_start", error=type(exc).__name__)


async def stop_shared_state() -> None:
    global _client
    client, _client = _client, None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass


async def _run(command: str, call: Callable[[Any], Awaitable[T]]) -> T:
    global _down_until
    client = _client
    if client is None:
        raise SharedStateUnavailable("not configured")
    if time.monotonic() < _down_until:
        raise SharedStateUnavailable("down")
    try:
        with timed("redis", command):
            return await asyncio.wait_for(call(client), COMMAND_TIMEOUT_S)
    except (asyncio.TimeoutError, OSError) as exc:
        failed = exc
    except Exception as exc:  # redis.exceptions.RedisError and its kind
        if not _is_redis_error(exc):
            raise
        failed = exc
    _down_until = time.monotonic() + DOWN_SECONDS
    log.warning("shared_state_unavailable", command=command, error=type(failed).__name__,
                retry_in_s=DOWN_SECONDS)
    raise SharedStateUnavailable(command) from failed


async def ping_ms() -> float:
    """One PING's round trip in ms (services/measures/round_trips.py). Raises SharedStateUnavailable."""
    async def ping(client: Any) -> float:
        started = time.perf_counter()
        await client.ping()
        return (time.perf_counter() - started) * 1000

    return await _run("PING", ping)


def _is_redis_error(exc: BaseException) -> bool:
    try:
        from redis.exceptions import RedisError
    except ImportError:  # pragma: no cover - redis is a pinned dependency
        return False
    return isinstance(exc, RedisError)


# --------------------------------- counters --------------------------------- #


async def read_counter(name: str) -> int:
    value = await _run("GET", lambda r: r.get(key(name)))
    return int(value or 0)


def _counter_start() -> int:
    """Where a new counter starts: microseconds of wall clock, so each one made again starts
    above the last (and far below the 64-bit limit of INCR)."""
    return time.time_ns() // 1000


async def bump_counter(name: str) -> int:
    """One more on the counter; a missing one is made at `_counter_start` first."""
    start = _counter_start()
    return int(await _run("INCR", lambda r: r.eval(_BUMP, 1, key(name), start)))


# ---------------------------------- leader ---------------------------------- #


async def first_since(name: str, now: float, window_s: float) -> tuple[float, bool]:
    """When the first caller of the last `window_s` seconds came (wall clock), and whether
    that is this caller. Two callers can both lead if the mark expires between their two
    commands: harmless where it is used (one more prompt-cache write)."""
    k = key("first", name)
    if await _run("SET", lambda r: r.set(k, repr(now), nx=True, px=max(1, int(window_s * 1000)))):
        return now, True
    held = await _run("GET", lambda r: r.get(k))
    return (now, True) if held is None else (float(held), False)


# ----------------------------------- locks ---------------------------------- #


async def take_lock(name: str, *, hold_s: float, wait_s: float, poll_s: float = 0.1) -> str:
    """Hold the lock `name` for every process; the token goes to `release_lock`.

    It expires after `hold_s` should its holder never release it (a killed
    process). Waits up to `wait_s` for another holder, then raises `LockBusy`.
    """
    k = key("lock", name)
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait_s
    while not await _run("SET", lambda r: r.set(k, token, nx=True, px=max(1, int(hold_s * 1000)))):
        if time.monotonic() >= deadline:
            raise LockBusy(name)
        await asyncio.sleep(poll_s)  # noqa: TID251 its turn at a lock, for `wait_s` at most
    return token


async def release_lock(name: str, token: str) -> None:
    """Never raises: a lock that can't be released now expires on its own."""
    try:
        await _run("EVAL", lambda r: r.eval(_RELEASE, 1, key("lock", name), token))
    except SharedStateUnavailable:
        pass


# -------------------------------- kept values -------------------------------- #


async def read_kept(name: str) -> Optional[str]:
    """What some process kept under `name`, or None (never kept, or expired)."""
    return await _run("GET", lambda r: r.get(key("kept", name)))


async def keep(name: str, value: str, *, ttl_s: float) -> None:
    """Keep `value` under `name` for every process, for `ttl_s` seconds."""
    await _run("SET", lambda r: r.set(key("kept", name), value, px=max(1, int(ttl_s * 1000))))


async def forget(name: str) -> bool:
    """Let go of what was kept under `name`: whether it was there to let go of. Of two callers
    forgetting the same value, only one hears True."""
    return bool(await _run("DEL", lambda r: r.delete(key("kept", name))))


def use_client_for_tests(client: Optional[Any]) -> None:
    """Install a stand-in client (None: unconfigured), with the breaker closed."""
    global _client, _down_until
    _client, _down_until = client, 0.0
