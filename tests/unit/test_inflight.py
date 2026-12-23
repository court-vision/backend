"""InFlight: concurrent identical calls share one execution; nothing outlives it.

The provider layer's own tests (test_provider_http.py) cover what makes two
GETs the same read; these pin the mechanism: one execution, independent of
which caller started it, cancelled only when nobody is left, and gone the
moment it settles.
"""

import asyncio

import pytest

from core import inflight
from core.inflight import InFlight, provider_write, write_epoch


async def _until(predicate, timeout=1.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


class _Upstream:
    """A call that blocks until released, counting how often it actually ran.
    It keeps the `seal` it was handed, so a test can close it to new callers."""

    def __init__(self):
        self.runs = 0
        self.cancelled = 0
        self.release = asyncio.Event()
        self.error = None
        self.seal = None

    async def __call__(self, seal):
        self.seal = seal
        self.runs += 1
        run = self.runs
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.error is not None:
            raise self.error
        return {"run": run}


@pytest.mark.unit
def test_concurrent_calls_with_one_key_run_once_and_share_the_result():
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        tasks = [asyncio.create_task(flights.run("k", upstream)) for _ in range(5)]
        await _until(lambda: upstream.runs == 1)
        await _settle()
        upstream.release.set()
        return upstream, await asyncio.gather(*tasks)

    upstream, results = asyncio.run(scenario())
    assert upstream.runs == 1
    assert results == [{"run": 1}] * 5
    assert (flights.started, flights.coalesced) == (1, 4)
    assert flights.stats()["in_flight"] == 0


@pytest.mark.unit
def test_different_keys_run_separately():
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        tasks = [asyncio.create_task(flights.run(key, upstream)) for key in ("a", "b", "a")]
        await _until(lambda: upstream.runs == 2)
        upstream.release.set()
        return upstream, await asyncio.gather(*tasks)

    upstream, results = asyncio.run(scenario())
    assert upstream.runs == 2
    assert results[0] == results[2] != results[1]


@pytest.mark.unit
def test_sequential_calls_are_not_cached():
    """In flight only: a call made after another finished runs again."""
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        upstream.release.set()
        first = await flights.run("k", upstream)
        second = await flights.run("k", upstream)
        return upstream, first, second

    upstream, first, second = asyncio.run(scenario())
    assert upstream.runs == 2
    assert (first, second) == ({"run": 1}, {"run": 2})
    assert flights.coalesced == 0


@pytest.mark.unit
def test_a_failure_reaches_every_waiter_and_frees_the_key():
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        upstream.error = RuntimeError("upstream down")
        tasks = [asyncio.create_task(flights.run("k", upstream)) for _ in range(3)]
        await _until(lambda: upstream.runs == 1)
        await _settle()
        upstream.release.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        upstream.error = None
        after = await flights.run("k", upstream)
        return upstream, outcomes, after

    upstream, outcomes, after = asyncio.run(scenario())
    assert all(isinstance(o, RuntimeError) and str(o) == "upstream down" for o in outcomes)
    assert outcomes[0] is outcomes[1] is outcomes[2]     # the same exception, not three
    assert after == {"run": 2} and upstream.runs == 2


@pytest.mark.unit
def test_the_first_caller_giving_up_does_not_cancel_the_shared_call():
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        leader = asyncio.create_task(flights.run("k", upstream))
        await _until(lambda: upstream.runs == 1)
        followers = [asyncio.create_task(flights.run("k", upstream)) for _ in range(2)]
        await _settle()
        leader.cancel()
        await _settle()
        upstream.release.set()
        results = await asyncio.gather(*followers)
        with pytest.raises(asyncio.CancelledError):
            await leader
        return upstream, results

    upstream, results = asyncio.run(scenario())
    assert results == [{"run": 1}, {"run": 1}]
    assert upstream.runs == 1 and upstream.cancelled == 0


@pytest.mark.unit
def test_when_every_caller_gives_up_the_call_is_cancelled_and_the_key_is_free():
    """A lone caller's cancellation still reaches the call, as it did before
    coalescing; and a caller arriving afterwards starts afresh rather than
    joining the cancellation."""
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        tasks = [asyncio.create_task(flights.run("k", upstream)) for _ in range(2)]
        await _until(lambda: upstream.runs == 1)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _until(lambda: upstream.cancelled == 1)
        assert flights.stats()["in_flight"] == 0
        upstream.release.set()
        return upstream, await flights.run("k", upstream)

    upstream, after = asyncio.run(scenario())
    assert upstream.cancelled == 1
    assert after == {"run": 2}


@pytest.mark.unit
def test_a_call_cancelled_before_it_ever_ran_leaves_nothing_behind():
    """A task cancelled before its first step never enters its own `finally`
    (loop shutdown does this); the done callback still clears the key."""
    flights = InFlight("test")

    async def scenario():
        upstream = _Upstream()
        upstream.release.set()
        caller = asyncio.create_task(flights.run("k", upstream))
        await asyncio.sleep(0)       # run() has created the call's task, which has not run yet
        flights._flights["k"].task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        await _settle()
        assert flights.stats()["in_flight"] == 0
        assert upstream.runs == 0
        return upstream, await flights.run("k", upstream)

    upstream, after = asyncio.run(scenario())
    assert upstream.runs == 1 and after == {"run": 1}


@pytest.mark.unit
def test_a_sealed_call_answers_its_waiters_but_takes_no_new_ones():
    """The provider layer seals a read before retrying it: callers already
    waiting share the retry, a caller arriving after the seal starts a call of
    its own, and the sealed call landing leaves the new one in place."""
    flights = InFlight("test")

    async def scenario():
        first, second = _Upstream(), _Upstream()
        early = [asyncio.create_task(flights.run("k", first)) for _ in range(2)]
        await _until(lambda: first.runs == 1)
        await _settle()
        first.seal()
        assert flights.stats()["in_flight"] == 0
        late = [asyncio.create_task(flights.run("k", second)) for _ in range(2)]
        await _until(lambda: second.runs == 1)
        await _settle()
        first.release.set()
        early_results = await asyncio.gather(*early)
        assert flights.stats()["in_flight"] == 1      # the sealed call landing did not evict the new one
        latest = asyncio.create_task(flights.run("k", second))
        await _settle()
        second.release.set()
        return first, second, early_results, await asyncio.gather(*late, latest)

    first, second, early_results, late_results = asyncio.run(scenario())
    assert early_results == [{"run": 1}] * 2
    assert late_results == [{"run": 1}] * 3
    assert first.runs == second.runs == 1
    assert (flights.started, flights.coalesced) == (2, 3)
    assert flights.stats()["in_flight"] == 0


@pytest.mark.unit
def test_cancelling_a_sealed_call_leaves_the_new_one_alone():
    """The last waiter of a sealed call giving up cancels that call only."""
    flights = InFlight("test")

    async def scenario():
        first, second = _Upstream(), _Upstream()
        old = asyncio.create_task(flights.run("k", first))
        await _until(lambda: first.runs == 1)
        first.seal()
        new = asyncio.create_task(flights.run("k", second))
        await _until(lambda: second.runs == 1)
        old.cancel()
        await asyncio.gather(old, return_exceptions=True)
        await _until(lambda: first.cancelled == 1)
        assert flights.stats()["in_flight"] == 1
        second.release.set()
        return second, await new

    second, result = asyncio.run(scenario())
    assert result == {"run": 1} and second.cancelled == 0


@pytest.mark.unit
def test_a_flight_stranded_on_another_loop_is_replaced_not_joined():
    """The registry is module state and outlives an event loop (each test gets
    its own). A call stranded on a loop that is no longer running can never
    finish on this one, so joining it would hang; a caller here starts afresh."""
    flights = InFlight("test")
    old_loop = asyncio.new_event_loop()
    stranded = _Upstream()
    caller = old_loop.create_task(flights.run("k", stranded))
    old_loop.run_until_complete(_until(lambda: stranded.runs == 1))
    assert flights.stats()["in_flight"] == 1          # mid-flight, and its loop has stopped

    async def scenario():
        upstream = _Upstream()
        upstream.release.set()
        return upstream, await asyncio.wait_for(flights.run("k", upstream), 1)

    try:
        upstream, result = asyncio.run(scenario())
        assert upstream.runs == 1 and result == {"run": 1}
        assert flights.coalesced == 0
    finally:
        caller.cancel()
        old_loop.run_until_complete(asyncio.gather(*asyncio.all_tasks(old_loop), return_exceptions=True))
        old_loop.close()


def _write(during=lambda: None, fail: Exception | None = None):
    """One provider write, returning what `during` returns while it runs."""
    async def bracket():
        async with provider_write():
            seen = during()
            if fail is not None:
                raise fail
            return seen
    return asyncio.run(bracket())


@pytest.mark.unit
def test_provider_write_bumps_the_epoch_when_it_starts_and_when_it_ends():
    before = write_epoch()
    during = _write(write_epoch)
    assert during == before + 1
    assert write_epoch() == before + 2


@pytest.mark.unit
def test_a_failed_write_still_closes_the_fence():
    before = write_epoch()
    with pytest.raises(RuntimeError):
        _write(fail=RuntimeError("writer down"))
    assert write_epoch() == before + 2


@pytest.mark.unit
def test_epoch_is_process_wide():
    """A module global, not a contextvar: a write in one request fences reads in every other."""
    assert isinstance(inflight._write_epoch, int)

    async def scenario():
        seen = []

        async def write():
            async with provider_write():
                await asyncio.sleep(0)

        async def read():
            seen.append(write_epoch())

        before = write_epoch()
        await asyncio.gather(write(), read())
        return before, seen

    before, seen = asyncio.run(scenario())
    assert seen == [before + 1]


# ------------------------- across worker processes ------------------------- #


def _another_process_writes(redis) -> None:
    """What a write in another worker leaves in Redis: the counter moved at its start and end."""
    async def bump():
        from core import shared_state
        await shared_state.bump_counter(inflight.SHARED_WRITES)
        await shared_state.bump_counter(inflight.SHARED_WRITES)
    asyncio.run(bump())


@pytest.mark.unit
def test_without_redis_a_request_changes_nothing():
    before = write_epoch()
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() == before


@pytest.mark.unit
def test_a_request_after_another_processs_write_moves_this_epoch(shared_redis):
    asyncio.run(inflight.observe_shared_writes())       # this process catches up first
    before = write_epoch()
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() == before                      # nothing new: reads still join

    _another_process_writes(shared_redis)
    asyncio.run(inflight.observe_shared_writes())
    after = write_epoch()
    assert after != before                              # nothing begun before the write is shared
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() == after                       # once per write seen, not per request


@pytest.mark.unit
def test_a_counter_redis_lost_still_fences_every_write_after(shared_redis):
    """Evicted, or Redis restarted without persistence: the counter starts again below
    what this process saw, and the next write elsewhere must still move this epoch."""
    from core import shared_state

    for _ in range(3):
        _another_process_writes(shared_redis)
    asyncio.run(inflight.observe_shared_writes())       # this process has seen 6
    shared_redis.values.pop(shared_state.key(inflight.SHARED_WRITES))
    before = write_epoch()
    _another_process_writes(shared_redis)                # the counter is back at 2
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() != before


@pytest.mark.unit
def test_a_counter_made_again_after_as_many_writes_still_fences(shared_redis, monkeypatch):
    """This process saw 2; Redis lost the counter, and another worker's one write took the new
    one to 2 writes as well. The new counter starts at the clock, not 0, so it reads as news."""
    from core import shared_state

    _another_process_writes(shared_redis)
    asyncio.run(inflight.observe_shared_writes())       # this process has seen 2
    shared_redis.values.pop(shared_state.key(inflight.SHARED_WRITES))
    monkeypatch.setattr(shared_state, "_counter_start", lambda: 1_764_000_000_000_000)   # the clock, later
    before = write_epoch()
    _another_process_writes(shared_redis)
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() != before


@pytest.mark.unit
def test_a_write_redis_couldnt_be_told_of_is_told_of_once_it_is_back(shared_redis, monkeypatch):
    from core import shared_state

    async def down(name):
        raise shared_state.SharedStateUnavailable("bump")

    async def write():
        async with provider_write():
            pass

    asyncio.run(inflight.observe_shared_writes())
    kept_at = inflight.write_stamp()
    with monkeypatch.context() as outage:
        outage.setattr(shared_state, "bump_counter", down)
        asyncio.run(write())
        assert inflight.write_stamp() != kept_at         # what was kept before it isn't taken here
        asyncio.run(inflight.observe_shared_writes())    # Redis can be read, and still not told
        assert inflight.write_stamp() != kept_at

    before = asyncio.run(shared_state.read_counter(inflight.SHARED_WRITES))
    asyncio.run(inflight.observe_shared_writes())        # the next request here tells the others
    told = asyncio.run(shared_state.read_counter(inflight.SHARED_WRITES))
    assert told == before + 1 and inflight.write_stamp() == f"shared:{told}" != kept_at
    asyncio.run(inflight.observe_shared_writes())        # once
    assert asyncio.run(shared_state.read_counter(inflight.SHARED_WRITES)) == told


@pytest.mark.unit
def test_a_write_here_moves_the_counter_every_process_reads(shared_redis):
    from core import shared_state

    asyncio.run(inflight.observe_shared_writes())
    counter = shared_state.key(inflight.SHARED_WRITES)
    start = int(shared_redis.values.get(counter, 0))
    during = _write(lambda: int(shared_redis.values[counter]))
    assert during == start + 1                          # told before the write is sent
    assert int(shared_redis.values[counter]) == start + 2   # and again before it answers
    before = write_epoch()
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() == before                      # its own write is not news here


@pytest.mark.unit
def test_a_cancelled_write_still_tells_the_other_processes(shared_redis):
    from core import shared_state

    counter = shared_state.key(inflight.SHARED_WRITES)

    async def scenario():
        started = asyncio.Event()

        async def write():
            async with provider_write():
                started.set()
                await asyncio.sleep(10)

        task = asyncio.create_task(write())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert int(shared_redis.values[counter]) == 2


@pytest.mark.unit
def test_redis_down_counts_as_a_write(shared_redis):
    """A request that can't learn of other processes' writes shares nothing begun before it."""
    asyncio.run(inflight.observe_shared_writes())
    shared_redis.fail = True
    before = write_epoch()
    asyncio.run(inflight.observe_shared_writes())
    assert write_epoch() == before + 1
    asyncio.run(inflight.observe_shared_writes())       # Redis left alone a while: still fresh
    assert write_epoch() == before + 2


@pytest.mark.unit
def test_a_write_still_goes_out_with_redis_down(shared_redis):
    shared_redis.fail = True
    before = write_epoch()
    assert _write(lambda: "sent") == "sent"
    assert write_epoch() == before + 2


@pytest.mark.unit
@pytest.mark.parametrize("path, observed", [
    ("/v1/internal/teams/overview", True),
    ("/v1/internal/jobs/lineup/evaluate", True),
    ("/v1/rankings", False),
    ("/ping", False),
])
def test_the_middleware_reads_the_counter_before_internal_routes_only(shared_redis, path, observed):
    order = []

    async def app(scope, receive, send):
        order.append("route")

    async def scenario():
        async def observe():
            order.append("observed")
        original = inflight.observe_shared_writes
        inflight.observe_shared_writes = observe
        try:
            await inflight.WriteFenceMiddleware(app)({"type": "http", "path": path}, None, None)
            await inflight.WriteFenceMiddleware(app)({"type": "lifespan"}, None, None)
        finally:
            inflight.observe_shared_writes = original

    asyncio.run(scenario())
    assert order == (["observed", "route", "route"] if observed else ["route", "route"])
