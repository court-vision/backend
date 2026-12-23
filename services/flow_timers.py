"""
Every timer the flows service should be holding, read from the rows (Backboard row `restate-flows`).

A flow's timer is Restate's, set by the step that wrote the row. This is the same thing told from the
other side: which rows are waiting, and for when. The flows service asks for it when it starts, and sets
whichever timer is missing or late, so what a flow holds always follows from the database: after
Restate's own storage was lost, after a hand-made change to a row, and once at the switch from due
events to flows, for the rows stored before it. The calendar's timer (the daily sweep of old question texts) has no
row: its time is worked out.
"""

from __future__ import annotations

from datetime import timezone

from db.base import db, run_db
from schemas.flows import Timer, Timers
from services import retention_flow
from services.team_flow import TEAM_TIMES_SQL

# One row per object: which kind, its key, and when its next step is due. A row that is already due says so.
TIMERS_SQL = """
SELECT 'Pickup', id::text, GREATEST(not_before_at, COALESCE(next_attempt_at, not_before_at))
FROM usr.scheduled_pickups WHERE status = 'pending'
UNION ALL
SELECT 'Lane', team_id::text, MIN(next_decision_at)
FROM usr.stream_lanes WHERE status = 'active' AND next_decision_at IS NOT NULL GROUP BY team_id
UNION ALL
SELECT 'Ask', team_id::text, MIN(due_at)
FROM usr.ai_asks WHERE state = 'pending' GROUP BY team_id
UNION ALL
SELECT 'Team', team_id::text, at FROM (""" + TEAM_TIMES_SQL + """) teams
ORDER BY 1, 2
"""


def _read() -> list[Timer]:
    return [Timer(object=obj, key=key, due_at=at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc))
            for obj, key, at in db.execute_sql(TIMERS_SQL).fetchall()]


async def timers() -> Timers:
    return Timers(timers=[*await run_db("flow_timers.read", _read), retention_flow.timer()])
