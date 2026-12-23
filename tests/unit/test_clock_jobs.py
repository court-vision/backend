"""
services/clock_jobs.py: Dime's check-ins on their due events (migration 0070), or a hand call. The look
itself is stubbed.
"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from schemas.events import EventIn, EventsReq
from services import clock_jobs


def due(event_id, kind, **keys):
    return EventIn(id=event_id, kind=kind, keys=keys)


def test_named_ids_are_taken_once_each_and_other_shapes_left():
    req = EventsReq(events=[due(1, "checkin.due", teams=[7]), due(2, "checkin.stale", checkins=[3]),
                            due(3, "checkin.due", teams=[9, 7]), due(4, "news.stored", items=[5]),
                            due(5, "checkin.due", teams="7"), due(6, "checkin.due", teams=[True, -2, 11])])
    assert clock_jobs.named_ids(req, "checkin.due", "teams") == [7, 9, 11]


@pytest.fixture
def dime(monkeypatch):
    from services.ai import checkins

    calls = {"checkins": []}

    async def checkins_run(now=None, *, team_ids=None, checkin_ids=(), answering=()):
        calls["checkins"].append((team_ids, list(checkin_ids), list(answering)))
        return {"off": False, "teams": 1, "started": [SimpleNamespace(checkin_id=3, team_id=21, kind="morning",
                                                                      nba_date=date(2026, 11, 10))],
                "missed": 0, "skipped": 0, "stale": 1, "requeued": 0}

    monkeypatch.setattr(checkins, "run_due", checkins_run)
    return calls


def test_check_in_events_name_the_teams_looked_at_and_the_check_ins_swept(dime):
    req = EventsReq(events=[due(1, "checkin.due", teams=[21]), due(2, "checkin.stale", checkins=[40]),
                            due(3, "checkin.due", teams=[22, 21])])
    resp = asyncio.run(clock_jobs.checkins(req))

    assert dime["checkins"] == [([21, 22], [40], [])]
    assert resp.data.events == 3 and resp.data.stale == 1 and resp.data.started[0].kind == "morning"


def test_a_schedule_change_looks_at_every_team(dime):
    req = EventsReq(events=[due(1, "schedule.changed", dates=["2026-11-10"]), due(2, "checkin.due", teams=[21])])
    asyncio.run(clock_jobs.checkins(req))
    # Every team, and the one whose own event came along is written again whatever its time
    assert dime["checkins"] == [(None, [], [21])]


def test_check_in_events_that_name_nothing_run_nothing_and_a_hand_call_looks_at_every_team(dime):
    resp = asyncio.run(clock_jobs.checkins(EventsReq(events=[due(1, "news.stored", items=[5])])))
    assert dime["checkins"] == [] and resp.data.teams == 0 and resp.data.events == 1
    asyncio.run(clock_jobs.checkins())
    assert dime["checkins"] == [(None, [], [])]
