"""
The check-ins' jobs: POST /v1/internal/jobs/checkins/run, one tick of Dime's
schedule, called by cron-runner's dime-checkins job every fifteen minutes
(services/ai/checkins.py); and
POST /v1/internal/jobs/asks/run, the asks that fell due, called by cron-runner's
dime-asks job every minute (services/ai/asks.py). Until the trigger runner's
step 3 the data platform made the scheduled calls. The check-ins they
start run on in the backend; the response says what started, not how it went.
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


class AskStarted(ApiModel):
    ask_id: int
    team_id: int
    checkin_id: int


class AskRunData(ApiModel):
    off: bool                                    # AI_ENABLED or AUTOPILOT_ENABLED is off: nothing ran
    started: list[AskStarted]                    # due asks whose check-in started
    waiting: int                                 # due, but their team has a check-in running: its end runs them
    closed: int                                  # due and closed instead: missed (an hour late) or skipped
    stale: int                                   # running check-ins whose process died, closed as failed
    requeued: int = 0                            # named asks not due yet: back on the bus at their time
    events: int = 0                              # the events the call carried (none for a hand call)


class AskRunResp(BaseResponse):
    data: Optional[AskRunData] = None
