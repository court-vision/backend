"""The daily sweep of what is kept only for a while, as a calendar step (services/retention_flow.py)."""

import asyncio
from datetime import datetime, timezone

import pytest

from services import retention_flow

pytestmark = pytest.mark.unit


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize("now, then", [
    (at(23, 9, 19), at(23, 9, 20)),
    (at(23, 9, 20), at(24, 9, 20)),     # the sweep that runs at 09:20 sets the next day's
    (at(23, 23), at(24, 9, 20)),
])
def test_the_next_sweep_is_the_next_0920_utc(now, then):
    assert retention_flow.next_sweep(now) == then


def test_a_sweep_answers_what_it_cleared_and_when_the_next_one_is(monkeypatch):
    async def redact(trigger):
        assert trigger == "flow"
        return 3

    ran = []

    async def run_db(name, operation):
        ran.append(operation)

    monkeypatch.setattr(retention_flow.questions, "redact_expired", redact)
    monkeypatch.setattr(retention_flow, "run_db", run_db)
    got = asyncio.run(retention_flow.sweep())
    assert got.redacted == 3
    assert ran == [retention_flow.guests.drop_idle]
    assert got.due_at > datetime.now(timezone.utc)
    assert (got.due_at.hour, got.due_at.minute) == (9, 20)


def test_a_sweep_that_fails_is_a_failed_step(monkeypatch):
    async def redact(trigger):
        raise RuntimeError("no database")

    monkeypatch.setattr(retention_flow.questions, "redact_expired", redact)
    with pytest.raises(RuntimeError):
        asyncio.run(retention_flow.sweep())


def test_the_timer_is_the_calendar_objects():
    got = retention_flow.timer()
    assert (got.object, got.key) == ("Calendar", "question-retention")
