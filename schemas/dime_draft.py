"""
Dime in the Draft desk (the Dime autopilot plan, step 7; services/dime/draft.py):
GET/PUT /v1/internal/drafts/{session_id}/dime, POST .../dime/notes and
POST .../dime/seat.
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import ConfigDict, Field

from schemas.common import ApiModel, BaseResponse
from schemas.handed_on import AsKept


class DimeDraftFacts(ApiModel):
    """The numbers the server read for a note. These are a recap's, of the user's seat (all null when it wasn't in
    the recap). A pick's are what the board said: pick, picks_until, on_clock, gone_before (the pick `gone` is
    about), top (three recommendations), gone (who won't last), punts, roster and needs. A plan has none."""
    model_config = ConfigDict(extra="allow", json_schema_serialization_defaults_required=False)

    complete: Optional[bool] = None
    seats: Optional[int] = Field(None, description="Seats in the draft")
    grade: Optional[str] = None
    place: Optional[int] = None
    value_over_slot: Optional[float] = None
    by_dime: Optional[int] = Field(None, description="Picks of the user's that Dime made")


class DimeDraftPick(ApiModel):
    """The player Dime chose for the user."""
    player_id: int = Field(description="NBA id")
    name: str
    position: Optional[str]
    team: Optional[str]
    reason: str = Field(description="One line on why, for this roster")


class DimeDraftTook(DimeDraftPick):
    """The pick Dime made, holding the seat."""
    overall_pick: int
    round: Optional[int]


class DimeDraftNote(ApiModel):
    """One note Dime wrote in the room: its words (`text`, null while it runs), the board's numbers
    the server read for it (`facts`), and what it set or made."""

    id: int
    kind: Literal["plan", "pick", "recap"]
    for_pick: Optional[int] = Field(None, description="A pick note: the user's overall pick it is about")
    seat: bool = Field(False, description="A pick Dime made itself, holding the user's seat in a mock")
    state: Literal["running", "done", "failed"]
    reason: Optional[str] = Field(None, description=(
        "Why it failed: an error code, no_pick (the turn chose or made no pick), stale, undone (the seat's pick "
        "was undone), taken (Dime's pick was drafted by another seat first, and Dime picked again), superseded "
        "(a note from before Dime chose players, replaced by Dime's pick)"))
    facts: AsKept[DimeDraftFacts]
    text: Optional[str] = None
    plan: Optional[str] = Field(None, description="A plan note: the plan it set")
    punts: Optional[list[str]] = Field(None, description="A plan note: the room's punts it set")
    punts_before: Optional[list[str]] = Field(None, description="A plan note: the room's punts before it")
    took: AsKept[Optional[DimeDraftTook]] = Field(None, description=(
        "The pick Dime made, holding the seat: the one a mock's seat note recorded, or, in a room that follows an "
        "ESPN draft, Dime's pick once ESPN named him for the user's team at for_pick"))
    pick: AsKept[Optional[DimeDraftPick]] = Field(None, description=(
        "Dime's pick (a pick note that is not the seat's): the player it would take at for_pick, whom the "
        "board highlights"))
    conversation_id: Optional[int] = Field(None, description="Opens in the AI desk")
    cost_usd: float = 0.0
    created_at: datetime
    finished_at: Optional[datetime] = None


class DimeDraftSeat(ApiModel):
    state: Literal["off", "drafting", "stopping"]
    reason: Optional[str] = Field(None, description=(
        "Why it last stopped: done, stopped, pick_failed, cap_blocked, pool_exhausted, blocked, or an error code"))
    live: bool = Field(False, description="Dime is drafting it now: in a mock its loop is still running (one whose "
                                          "process died reads false), in a room that follows an ESPN draft the "
                                          "draft isn't over")
    espn: bool = Field(False, description="The room follows an ESPN draft, so nothing on the server drafts the seat: "
                                          "the room in the user's browser sends Dime's pick to ESPN")


class DimeDraftRoom(ApiModel):
    enabled: bool = Field(description="AI_ENABLED on the server")
    available: bool = Field(description="enabled, the caller is on the AI desk's list, and their Dime in draft rooms "
                                        "switch is on: the room shows Dime")
    switched_off: bool = Field(False, description="enabled and on the list, but the account's Dime in draft rooms "
                                                  "switch (Account, AI and automation) is off")
    lead: int = Field(description="The room asks for Dime's pick once the user's pick is this many picks away, "
                                  "the pick on the clock included")
    notes_on: bool = Field(description="The old notes switch, kept on the room; the Draft lab no longer reads it "
                                       "(Dime's pick comes whenever Dime in draft rooms is on)")
    seat: DimeDraftSeat
    can_seat: Optional[bool] = Field(None, description="Dime can hold the user's seat here (a mock, or a room that "
                                                      "follows an ESPN draft)")
    seat_blocker: Optional[str] = Field(None, description="Why it can't, in a line")
    running: Optional[int] = Field(None, description="The note being written now")
    notes: list[DimeDraftNote] = Field(default_factory=list, description="Newest first")
    chat_id: Optional[int] = Field(None, description="The room's Dime chat (a conversation of kind room), once "
                                                     "the user has started one: GET /ai/conversations/{id} reads it "
                                                     "and its turns go to /ai/conversations/{id}/turns")


class DimeDraftRoomResp(BaseResponse):
    data: Optional[DimeDraftRoom] = None


class DimeDraftRoomReq(ApiModel):
    notes: bool = Field(description="A note when each of the user's picks is near")


class DimeDraftNoteReq(ApiModel):
    kind: Literal["plan", "pick", "recap"]
    wait: bool = Field(False, description="Answer once the note is written, not as it starts")


class DimeDraftNoteResp(BaseResponse):
    data: Optional[DimeDraftNote] = None


class DimeDraftSeatReq(ApiModel):
    on: bool = Field(description="true: Dime drafts the user's seat to the end; false: hand it back (in a mock, after "
                                "the pick it is making)")


class DimeDraftChatReq(ApiModel):
    fresh: bool = Field(False, description="Start a new chat in place of the room's current one (a full chat "
                                           "starts over; the old one is kept)")
