"""services/desks/week_hold.py: the week a Week desk was last drawn from, kept so a press on it reads
nothing, and never handed back once the league is at another mark."""

import asyncio
import json

import pytest

from core import shared_state
from services.desks import week_hold

pytestmark = pytest.mark.unit

USER, TEAM = 42, 7
WEEK = {"body": {"week": {"matchup_period": 10}}}
MARK = "version 12, moved None"


@pytest.fixture(autouse=True)
def nothing_kept():
    week_hold.clear()
    yield
    week_hold.clear()


def run(coro):
    return asyncio.run(coro)


def keep(**kw):
    run(week_hold.keep(USER, TEAM, "week", WEEK, MARK, **kw))


def test_what_was_kept_is_handed_back():
    assert run(week_hold.take(USER, TEAM, "week", MARK)) is None
    keep()
    assert run(week_hold.take(USER, TEAM, "week", MARK)) == WEEK


def test_it_is_one_user_s_one_team_s_and_one_thing():
    keep()
    assert run(week_hold.take(43, TEAM, "week", MARK)) is None
    assert run(week_hold.take(USER, 8, "week", MARK)) is None
    assert run(week_hold.take(USER, TEAM, "pool", MARK)) is None


@pytest.mark.parametrize("now", ["version 13, moved None", "version 12, moved 2026-12-31 10:00:00+00:00"])
def test_a_move_or_a_change_of_the_league_since_makes_it_unusable(now):
    keep()
    assert run(week_hold.take(USER, TEAM, "week", now)) is None


def test_it_expires(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(week_hold.time, "monotonic", lambda: clock[0])
    keep(ttl_s=60)
    clock[0] += 59
    assert run(week_hold.take(USER, TEAM, "week", MARK)) == WEEK
    clock[0] += 1
    assert run(week_hold.take(USER, TEAM, "week", MARK)) is None


def test_only_so_many_are_kept(monkeypatch):
    monkeypatch.setattr(week_hold, "MAX_OWN", 2)
    for team in (1, 2, 3):
        run(week_hold.keep(USER, team, "week", WEEK, MARK))
    assert [run(week_hold.take(USER, team, "week", MARK)) for team in (1, 2, 3)] == [None, WEEK, WEEK]


# ---- with Redis: every process's ----


def test_another_process_takes_it_up(shared_redis):
    keep()
    week_hold.clear()                                # what this process alone kept
    assert run(week_hold.take(USER, TEAM, "week", MARK)) == WEEK


def test_what_the_build_before_kept_is_nothing_kept(shared_redis):
    run(shared_state.keep(f"week:{TEAM}:week", json.dumps({"user_id": USER, "stamp": 3, "value": WEEK}), ttl_s=60))
    assert run(week_hold.take(USER, TEAM, "week", MARK)) is None


def test_a_redis_that_can_t_be_asked_is_nothing_kept(shared_redis):
    keep()
    shared_redis.fail = True
    assert run(week_hold.take(USER, TEAM, "week", MARK)) is None
    keep()                                           # and keeping is given up on, quietly
