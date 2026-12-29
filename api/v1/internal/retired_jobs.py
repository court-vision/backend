"""
The four routes gofer called while it listened to the event bus (deleted by migration 0095). The durable flows
do that work now, through api/v1/internal/flows.py.

Nobody calls these: they answer 410 and do nothing. They are here, with the shapes they had, because typestry
takes a route away only once main has said it is `deprecated`. When this build's contract is out, delete the
file, its line in main.py and tests/api/test_retired_jobs.py.
"""

from datetime import date, datetime
from typing import Any, Literal, NoReturn, Optional

from fastapi import APIRouter, Security
from pydantic import Field

from cv_core.errors import AppError
from cv_core.pipeline_auth import verify_pipeline_token
from schemas.common import ApiModel, BaseResponse

router = APIRouter(prefix="/jobs", tags=["internal jobs"], dependencies=[Security(verify_pipeline_token)],
                   deprecated=True)


class EventIn(ApiModel):
    id: int = Field(gt=0)
    kind: str = Field(max_length=64)
    keys: dict[str, Any] = Field(default_factory=dict)
    at: Optional[datetime] = None
    due_at: Optional[datetime] = None


class EventsReq(ApiModel):
    trigger: Literal["event", "clock"] = "event"
    events: list[EventIn] = Field(default_factory=list, max_length=1000)


class CheckinStarted(ApiModel):
    checkin_id: int
    team_id: int
    kind: str
    date: date


class CheckinRunData(ApiModel):
    off: bool
    teams: int
    started: list[CheckinStarted]
    missed: int
    skipped: int
    stale: int
    requeued: int = 0
    events: int = 0


class CheckinRunResp(BaseResponse):
    data: Optional[CheckinRunData] = None


class QuestionRetentionData(ApiModel):
    redacted: int


class QuestionRetentionResp(BaseResponse):
    data: Optional[QuestionRetentionData] = None


class DimeEventsData(ApiModel):
    off: bool
    verdicts: int
    news: int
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
    teams: int
    applied: int
    emailed: int
    error: Optional[str] = None


class LateScratchEventsData(ApiModel):
    changes: int
    answered: list[LateScratchAnswer]
    already_answered: int
    superseded: int = 0
    busy: int = 0
    unreadable: int


class LateScratchEventsResp(BaseResponse):
    data: Optional[LateScratchEventsData] = None


def _gone() -> NoReturn:
    raise AppError("JOB_RETIRED", "The durable flows do this now", status_code=410, log_level="warning")


@router.post("/checkins/run", response_model=CheckinRunResp)
async def run_checkins(req: Optional[EventsReq] = None):
    """Gone: a team's flow starts Dime's check-ins."""
    _gone()


@router.post("/ai/questions/redact", response_model=QuestionRetentionResp)
async def redact_questions():
    """Gone: the calendar's flow redacts old questions."""
    _gone()


@router.post("/events/dime", response_model=DimeEventsResp)
async def dime_events(req: EventsReq):
    """Gone: a source's flow tells Dime's teams what changed."""
    _gone()


@router.post("/events/late-scratch", response_model=LateScratchEventsResp)
async def late_scratch_events(req: EventsReq):
    """Gone: a late scratch is a flow of its own."""
    _gone()
