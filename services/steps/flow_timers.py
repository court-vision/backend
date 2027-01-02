"""
Every timer the flows service should be holding, read from the rows (Backboard row `restate-flows`).

A flow's timer is Restate's, set by the step that wrote the row. This is the same thing told from the
other side: which rows are waiting, and for when. The flows service asks for it when it starts, and sets
whichever timer is missing or late, so what a flow holds always follows from the database: after
Restate's own storage was lost, after a hand-made change to a row, and once at the switch from due
events to flows, for the rows stored before it. The calendar's timer (the daily sweep of old question texts) has no
row: its time is worked out, as a team's before the first tip is, from its settings and the schedule
(services/moves/pre_game.py).

A pickup stored within the last minute is left out: the flow that stored it is giving it its time, behind a cancel that
may be in line for it. The flows service reads the list a second time five minutes after it starts.

It asks each morning too, which is when last night is looked back on.
"""

from __future__ import annotations

from datetime import datetime, timezone

from cv_core.logging import get_logger
from db.base import db, run_db
from schemas.flows import Timer, Timers
from services.moves import pre_game
from services.steps import retention_flow, team_flow

log = get_logger("flow_timers")

# One row per object: which kind, its key, and when its next step is due. A row that is already due says so.
TIMERS_SQL = """
SELECT 'Pickup', id::text, GREATEST(not_before_at, COALESCE(next_attempt_at, not_before_at))
FROM usr.scheduled_pickups WHERE status = 'pending' AND created_at < now() - interval '1 minute'
UNION ALL
SELECT 'Lane', team_id::text, MIN(next_decision_at)
FROM usr.stream_lanes WHERE status = 'active' AND next_decision_at IS NOT NULL GROUP BY team_id
UNION ALL
SELECT 'Ask', team_id::text, MIN(due_at)
FROM usr.ai_asks WHERE state = 'pending' GROUP BY team_id
ORDER BY 1, 2
"""


def _read(now: datetime) -> list[Timer]:
    rows = [Timer(object=obj, key=key, due_at=at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc))
            for obj, key, at in db.execute_sql(TIMERS_SQL).fetchall()]
    teams = [Timer(object="Team", key=str(team_id), due_at=at) for team_id, at in sorted(team_flow.times(now).items())]
    return [*rows, *teams]


async def timers() -> Timers:
    now = datetime.now(timezone.utc)
    found = await run_db("flow_timers.read", _read, now)
    try:
        await run_db("flow_timers.last_night", pre_game.check_last_night, now)
    except Exception:       # the timers are what was asked for
        log.exception("last_night_not_checked")
    return Timers(timers=[*found, retention_flow.timer()])
