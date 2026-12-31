"""services/desks/week_hold.py: the week a Week desk was last drawn from, kept so a press on it reads
nothing, and never handed back across a write."""

import asyncio

import pytest

from core import inflight, shared_state
from services.desks import week_hold

pytestmark = pytest.mark.unit

USER, TEAM = 42, 7
WEEK = {"body": {"week": {"matchup_period": 10}}}


@pytest.fixture(autouse=True)
def nothing_kept():
    week_hold.clear()
    yield
    week_hold.clear()


def run(coro):
    return asyncio.run(coro)


def keep(**kw):
    run(week_hold.keep(USER, TEAM, "week", WEEK, inflight.write_stamp(), **kw))


def test_what_was_kept_is_handed_back():
    assert run(week_hold.take(USER, TEAM, "week")) is None
    keep()
    assert run(week_hold.take(USER, TEAM, "week")) == WEEK


def test_it_is_one_user_s_one_team_s_and_one_thing():
    keep()
    assert run(week_hold.take(43, TEAM, "week")) is None
    assert run(week_hold.take(USER, 8, "week")) is None
    assert run(week_hold.take(USER, TEAM, "pool")) is None


def test_a_write_since_makes_it_unusable():
    keep()

    async def write():
        async with inflight.provider_write():
            pass

    run(write())
    assert run(week_hold.take(USER, TEAM, "week")) is None


def test_a_read_a_write_ran_through_is_not_kept():
    stamp = inflight.write_stamp()
    inflight._bump_write_epoch()
    run(week_hold.keep(USER, TEAM, "week", WEEK, stamp))
    assert run(week_hold.take(USER, TEAM, "week")) is None


def test_it_expires(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(week_hold.time, "monotonic", lambda: clock[0])
    keep(ttl_s=60)
    clock[0] += 59
    assert run(week_hold.take(USER, TEAM, "week")) == WEEK
    clock[0] += 1
    assert run(week_hold.take(USER, TEAM, "week")) is None


def test_only_so_many_are_kept(monkeypatch):
    monkeypatch.setattr(week_hold, "MAX_OWN", 2)
    for team in (1, 2, 3):
        run(week_hold.keep(USER, team, "week", WEEK, inflight.write_stamp()))
    assert [run(week_hold.take(USER, team, "week")) for team in (1, 2, 3)] == [None, WEEK, WEEK]


# ---- with Redis: every process's ----


def test_another_process_takes_it_up_until_any_process_writes(shared_redis):
    run(inflight.observe_shared_writes())
    keep()
    # another process: its own epoch is nothing like this one's, the shared counter is the same
    inflight._bump_write_epoch()
    assert run(week_hold.take(USER, TEAM, "week")) == WEEK
    run(shared_state.bump_counter(inflight.SHARED_WRITES))
    run(inflight.observe_shared_writes())            # as each request does first
    assert run(week_hold.take(USER, TEAM, "week")) is None


def test_a_redis_that_can_t_be_asked_is_nothing_kept(shared_redis):
    keep()
    shared_redis.fail = True
    assert run(week_hold.take(USER, TEAM, "week")) is None
    keep()                                           # and keeping is given up on, quietly
