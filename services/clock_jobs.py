"""
Clock jobs: what gofer calls on a clock ("One trigger runner: cron-runner", step 3), and Dime's
check-ins on their due events.

- Dime's check-ins (POST /jobs/checkins/run): not a clock (migration 0070). A switched-on team holds
  its next look at the schedule on the bus (checkin.due {teams}), a running check-in the time it
  counts as dead (checkin.stale {checkins}); gofer calls with the events at those times, and a change
  to the schedule (schedule.changed) looks at every team. A hand call with no body looks at every team
  itself (services/ai/checkins.py).
- The question retention sweep (POST /jobs/ai/questions/redact, daily): services/ai/questions.py.

The scheduled pickups, the stream lanes and Dime's asks were here until they became durable flows
(services/pickup_flow.py, services/lane_flow.py, services/ask_flow.py).

A failure to make the run raises, so the route answers 500 and gofer reports the run failed
(the data platform alerts on a streak of them) and sends its events again.
"""

from __future__ import annotations

from typing import Optional

from schemas.autopilot import CheckinRunData, CheckinRunResp, CheckinStarted
from schemas.common import ApiStatus
from schemas.events import EventsReq

# The due events' kinds, and the key each names its rows by (migration 0070).
CHECKIN_DUE, CHECKIN_STALE = "checkin.due", "checkin.stale"
# Every team's next look is written again when the schedule changes (migration 0066)
SCHEDULE_CHANGED = "schedule.changed"


def named_ids(req: EventsReq, kind: str, key: str) -> list[int]:
    """The row ids the events of `kind` name under `key`, in order, once each. A key that is not a
    list of ids names nothing (an event of another shape is left alone)."""
    out: dict[int, None] = {}
    for event in req.events:
        if event.kind != kind:
            continue
        ids = event.keys.get(key)
        if not isinstance(ids, list):
            continue
        for i in ids:
            if isinstance(i, int) and not isinstance(i, bool) and i > 0:
                out[i] = None
    return list(out)


async def checkins(req: Optional[EventsReq] = None) -> CheckinRunResp:
    """One look at Dime's check-in schedule: the teams the checkin.due events name, the check-ins the
    checkin.stale events name, or every switched-on team when the schedule changed or with no events
    (a hand call)."""
    from services.ai import checkins as dime_checkins

    if req is None:
        out = await dime_checkins.run_due()
    else:
        team_ids = named_ids(req, CHECKIN_DUE, "teams")
        checkin_ids = named_ids(req, CHECKIN_STALE, "checkins")
        if any(e.kind == SCHEDULE_CHANGED for e in req.events):
            out = await dime_checkins.run_due(checkin_ids=checkin_ids, answering=team_ids)
        elif team_ids or checkin_ids:
            out = await dime_checkins.run_due(team_ids=team_ids, checkin_ids=checkin_ids)
        else:
            return CheckinRunResp(status=ApiStatus.SUCCESS, message="The events name no team or check-in",
                                  data=CheckinRunData(off=False, teams=0, started=[], missed=0, skipped=0, stale=0,
                                                      events=len(req.events)))
    started = [CheckinStarted(checkin_id=s.checkin_id, team_id=s.team_id, kind=s.kind, date=s.nba_date)
               for s in out["started"]]
    return CheckinRunResp(
        status=ApiStatus.SUCCESS,
        message="Check-ins are off" if out["off"] else f"Started {len(started)} check-in(s)",
        data=CheckinRunData(off=out["off"], teams=out["teams"], started=started, missed=out["missed"],
                            skipped=out["skipped"], stale=out["stale"], requeued=out["requeued"],
                            events=len(req.events) if req is not None else 0),
    )
