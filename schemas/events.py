"""
What cron-runner posts to an event job (the trigger runner's bus, migrations 0066, 0067 and 0069):
the events that started the run, oldest first (due events soonest due first), as ops.events holds
them. A clock run of the same job posts no body. `keys` is what the event touched, by kind
(news.stored {items}, verdict.reaction {players, dates, changes}, pickup.due {pickups}, ...); a job
reads the kinds it takes and leaves the rest. A due event (0069) carries `due_at`, the row's time
it was sent for.
"""

from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import Field

from schemas.common import ApiModel, BaseResponse
from schemas.autopilot import CheckinStarted


class EventIn(ApiModel):
    id: int = Field(gt=0)
    kind: str = Field(max_length=64)
    keys: dict[str, Any] = Field(default_factory=dict)
    at: Optional[datetime] = None
    due_at: Optional[datetime] = None            # a due event's time (migration 0069)


class EventsReq(ApiModel):
    """POST body of an event job. cron-runner sends at most 200 events a call."""

    trigger: Literal["event", "clock"] = "event"
    events: list[EventIn] = Field(default_factory=list, max_length=1000)


class DimeEventsData(ApiModel):
    off: bool                                    # AI_ENABLED or AUTOPILOT_ENABLED is off: nothing recorded
    verdicts: int                                # (player, game date) pairs the events carried
    news: int                                    # news items the events carried
    teams: int
    facts: int
    recorded: int
    started: list[CheckinStarted]


class DimeEventsResp(BaseResponse):
    data: Optional[DimeEventsData] = None


class LateScratchAnswer(ApiModel):
    event_id: int
    player_id: int
    game_date: date
    verdict: str
    teams: int                                   # teams at notify or act it was planned for
    applied: int                                 # swaps written
    emailed: int                                 # owners emailed
    error: Optional[str] = None


class LateScratchEventsData(ApiModel):
    changes: int                                 # verdict changes the events carried
    answered: list[LateScratchAnswer]
    already_answered: int                        # sent before (a retry): not answered again
    superseded: int = 0                          # the verdict has moved on since: the newer change answers
    busy: int = 0                                # another call holds the claim: sent again later
    unreadable: int                              # a change the swap can't take (a verdict it does not answer)


class LateScratchEventsResp(BaseResponse):
    data: Optional[LateScratchEventsData] = None
