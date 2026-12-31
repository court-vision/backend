"""
The daily sweep of what is kept only for a while, as a step of the calendar's flow (Backboard row
`restate-flows`), at 09:20 UTC: every question past 90 days loses its text and context
(services/dime/questions.py), and every guest who stopped coming is deleted (services/accounts/guests.py).

The flows service's Calendar object holds the timer and calls the step; each answer says when the next
sweep is. A sweep that fails is a failed step (a 500), which the object tries again minutes later.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from db.base import run_db
from schemas.flows import RetentionAnswer, Timer
from services.accounts import guests
from services.dime import questions

JOB = "question-retention"          # the Calendar object's key
SWEEP_AT = time(9, 20, tzinfo=timezone.utc)


def next_sweep(now: datetime) -> datetime:
    """The first 09:20 UTC after `now`."""
    today = datetime.combine(now.astimezone(timezone.utc).date(), SWEEP_AT)
    return today if today > now else today + timedelta(days=1)


async def sweep() -> RetentionAnswer:
    rows = await questions.redact_expired()
    await run_db("guests.drop_idle", guests.drop_idle)
    return RetentionAnswer(redacted=rows, due_at=next_sweep(datetime.now(timezone.utc)))


def timer() -> Timer:
    return Timer(object="Calendar", key=JOB, due_at=next_sweep(datetime.now(timezone.utc)))
