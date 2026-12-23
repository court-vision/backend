"""core/shared_state.py: what the worker processes agree on, in Redis, and how a
Redis that is missing, slow or down leaves every caller its own fallback."""

import asyncio
import time

import pytest

from core import shared_state
from core.settings import settings

pytestmark = pytest.mark.unit

_REAL_COUNTER_START = shared_state._counter_start     # the shared_redis fixture starts counters at 0


def run(coro):
    return asyncio.run(coro)


def test_unconfigured_is_unavailable_at_once():
    assert not shared_state.configured()
    with pytest.raises(shared_state.SharedStateUnavailable):
        run(shared_state.read_counter("x"))


def test_keys_belong_to_the_environment():
    assert shared_state.key("lock", "late-scratch:team:5") == f"cv:{settings.environment}:lock:late-scratch:team:5"


def test_counters(shared_redis):
    assert run(shared_state.read_counter("writes")) == 0
    assert run(shared_state.bump_counter("writes")) == 1
    assert run(shared_state.bump_counter("writes")) == 2
    assert run(shared_state.read_counter("writes")) == 2


def test_a_kept_value_is_let_go_of_once(shared_redis):
    run(shared_state.keep("plan:1", "x", ttl_s=60))
    assert run(shared_state.read_kept("plan:1")) == "x"
    assert run(shared_state.forget("plan:1")) is True
    assert run(shared_state.read_kept("plan:1")) is None
    assert run(shared_state.forget("plan:1")) is False     # a second caller finds it gone


def test_a_counter_made_again_starts_above_the_one_lost(shared_redis, monkeypatch):
    """Redis lost the counter (evicted, restarted without persistence): the new one starts at
    the clock, so it never comes back to a value the old one held."""
    monkeypatch.setattr(shared_state, "_counter_start", _REAL_COUNTER_START)
    first = run(shared_state.bump_counter("writes"))
    shared_redis.values.clear()
    time.sleep(0.002)
    again = run(shared_state.bump_counter("writes"))
    assert again > first + 1


def test_a_failed_command_leaves_redis_alone_for_a_while(shared_redis, monkeypatch):
    shared_redis.fail = True
    with pytest.raises(shared_state.SharedStateUnavailable):
        run(shared_state.read_counter("writes"))
    assert shared_redis.calls == 1
    shared_redis.fail = False
    with pytest.raises(shared_state.SharedStateUnavailable):
        run(shared_state.read_counter("writes"))        # not asked: still inside DOWN_SECONDS
    assert shared_redis.calls == 1
    monkeypatch.setattr(shared_state, "_down_until", 0.0)  # DOWN_SECONDS have passed
    assert run(shared_state.read_counter("writes")) == 0
    assert shared_redis.calls == 2


def test_a_slow_command_is_given_up_on(shared_redis, monkeypatch):
    async def slow(key):
        await asyncio.sleep(5)

    monkeypatch.setattr(shared_state, "COMMAND_TIMEOUT_S", 0.01)
    monkeypatch.setattr(shared_redis, "get", slow)
    with pytest.raises(shared_state.SharedStateUnavailable):
        run(shared_state.read_counter("writes"))


def test_a_bug_is_not_mistaken_for_redis_being_down(shared_redis, monkeypatch):
    async def broken(key):
        raise KeyError("ours")

    monkeypatch.setattr(shared_redis, "get", broken)
    with pytest.raises(KeyError):
        run(shared_state.read_counter("writes"))
    assert shared_state._down_until == 0.0


# ---------------------------------- leader ---------------------------------- #


def test_the_first_caller_leads_until_the_window_closes(shared_redis):
    assert run(shared_state.first_since("leader", 1000.0, 240)) == (1000.0, True)
    assert run(shared_state.first_since("leader", 1003.5, 240)) == (1000.0, False)   # another process, soon after
    shared_redis.now += 240
    assert run(shared_state.first_since("leader", 1240.0, 240)) == (1240.0, True)


# ----------------------------------- locks ---------------------------------- #


def test_one_holder_at_a_time(shared_redis):
    token = run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))
    with pytest.raises(shared_state.LockBusy):
        run(shared_state.take_lock("team:5", hold_s=120, wait_s=0.05, poll_s=0.01))
    other = run(shared_state.take_lock("team:6", hold_s=120, wait_s=0))   # another team is its own lock
    run(shared_state.release_lock("team:5", token))
    run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))
    assert other != token


def test_a_waiter_takes_the_lock_once_it_is_released(shared_redis):
    async def scenario():
        token = await shared_state.take_lock("team:5", hold_s=120, wait_s=0)
        waiter = asyncio.create_task(shared_state.take_lock("team:5", hold_s=120, wait_s=1, poll_s=0.01))
        await asyncio.sleep(0.03)
        assert not waiter.done()
        await shared_state.release_lock("team:5", token)
        return await waiter

    assert run(scenario())


def test_a_dead_holders_lock_expires(shared_redis):
    run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))
    shared_redis.now += 120
    run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))


def test_only_the_holder_releases(shared_redis):
    """A holder whose lock expired and was taken over must not free the new holder's."""
    stale = run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))
    shared_redis.now += 120
    current = run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))
    run(shared_state.release_lock("team:5", stale))
    assert shared_redis.values[shared_state.key("lock", "team:5")] == current


def test_releasing_never_raises(shared_redis):
    token = run(shared_state.take_lock("team:5", hold_s=120, wait_s=0))
    shared_redis.fail = True
    run(shared_state.release_lock("team:5", token))     # it expires on its own


# --------------------------------- starting --------------------------------- #


def test_nothing_starts_without_redis(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_storage_uri", None)
    run(shared_state.start_shared_state())
    assert not shared_state.configured()


def test_a_storage_that_is_not_redis_is_left_alone(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "rate_limit_storage_uri", SecretStr("memory://"))
    run(shared_state.start_shared_state())
    assert not shared_state.configured()


def test_an_unreachable_redis_does_not_fail_startup(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "rate_limit_storage_uri", SecretStr("redis://127.0.0.1:1/0"))
    monkeypatch.setattr(shared_state, "CONNECT_TIMEOUT_S", 0.2)
    try:
        run(shared_state.start_shared_state())
        assert shared_state.configured()
        with pytest.raises(shared_state.SharedStateUnavailable):
            run(shared_state.read_counter("writes"))
    finally:
        run(shared_state.stop_shared_state())
    assert not shared_state.configured()
