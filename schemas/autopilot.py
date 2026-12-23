"""
The check-ins' job: POST /v1/internal/jobs/checkins/run, a look at Dime's schedule on its due
events, called by gofer's dime-checkins job (services/ai/checkins.py). The check-ins it starts
run on in the backend; the response says what started, not how it went.
"""

from datetime import date
from typing import Optional

from schemas.common import ApiModel, BaseResponse


class CheckinStarted(ApiModel):
    checkin_id: int
    team_id: int
    kind: str
    date: date


class CheckinRunData(ApiModel):
    off: bool                                    # AI_ENABLED or AUTOPILOT_ENABLED is off: nothing ran
    teams: int                                   # switched-on teams of accounts with CV AI
    started: list[CheckinStarted]
    missed: int                                  # windows that closed before their check-in could run
    skipped: int                                 # refused: the monthly budget, the day's cap
    stale: int                                   # running check-ins whose process died, closed as failed
    requeued: int = 0                            # check-ins named stale before their time: back on the bus
    events: int = 0                              # the events the call carried (none for a hand call)


class CheckinRunResp(BaseResponse):
    data: Optional[CheckinRunData] = None
