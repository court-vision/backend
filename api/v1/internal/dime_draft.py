"""
Dime in the Draft desk (the Dime autopilot plan, step 7; services/dime/draft.py).

`/drafts/{session_id}/dime` is Dime's side of one draft room: its notes (its pick
for the user's next pick, a recap), the room's Dime chat, and the user's seat, which
Dime can draft to the end in a mock or in a room that follows an ESPN draft. Every note is an agent turn
started here by the user, on the AI desk's spend line. It comes with the AI desk
(AI_ENABLED and the account's place on its list); the GET never refuses, so the room
can hide Dime.
"""

from cv_core.errors import NotFoundError
from fastapi import APIRouter, Body, Depends

from api.deps import OwnedDraftSessionContext, get_basketball_session, get_owned_session
from schemas.ai import AiConversationResp
from schemas.common import ApiStatus
from schemas.dime_draft import (
    DimeDraftChatReq,
    DimeDraftNote,
    DimeDraftNoteReq,
    DimeDraftNoteResp,
    DimeDraftRoom,
    DimeDraftRoomReq,
    DimeDraftRoomResp,
    DimeDraftSeatReq,
)
from services.dime import draft as dime
from services.dime.agent_service import AgentService

router = APIRouter(prefix="/drafts", tags=["Drafts"])

_ERRORS = {
    403: {"description": "The caller is not on the AI desk's invite list (AI_INVITE_ONLY)"},
    404: {"description": "No such room, or it is not the caller's (DRAFT_SESSION_NOT_FOUND)"},
    503: {"description": "Turned off (AI_DISABLED)"},
}


@router.get(
    "/{session_id}/dime",
    response_model=DimeDraftRoomResp,
    summary="Dime in a draft room: its notes, its chat and the user's seat",
    description=(
        "What Dime has written in the room, newest first (its pick for each of the user's picks, with the "
        "player in `pick`; a recap; older rooms' plans; each with the board's numbers the server read for it "
        "in `facts`), whether a note is being written now, how near the user's pick is when the room asks "
        "for Dime's pick (`lead`), the room's Dime chat (`chat_id`, once started), and whether Dime holds the user's seat. Never refuses for a switched-off server or a user "
        "off the AI desk's list: `available` says whether the room shows Dime at all, and `switched_off` "
        "that the account turned Dime in draft rooms off (Account, AI and automation)."
    ),
    responses={404: _ERRORS[404]},
)
async def get_dime(session: OwnedDraftSessionContext = Depends(get_owned_session)) -> DimeDraftRoomResp:
    data = await dime.room_view(session.user_id, session)
    return DimeDraftRoomResp(status=ApiStatus.SUCCESS, message="Dime in this room", data=DimeDraftRoom(**data))


@router.put(
    "/{session_id}/dime",
    response_model=DimeDraftRoomResp,
    summary="Switch Dime's note at each of the user's picks on or off",
    description=(
        "With `notes` on, the room asks Dime for a note whenever the user's pick is `lead` picks away or "
        "nearer, one per pick. Each note is a turn on the AI desk's budget."
    ),
    responses={**_ERRORS, 409: {"description": "The account's Dime in draft rooms switch is off (AI_DRAFT_SWITCHED_OFF)"}},
)
async def set_dime(
    req: DimeDraftRoomReq, session: OwnedDraftSessionContext = Depends(get_basketball_session)
) -> DimeDraftRoomResp:
    data = await dime.set_notes(session.user_id, session, req.notes)
    message = "Notes at your picks on" if req.notes else "Notes at your picks off"
    return DimeDraftRoomResp(status=ApiStatus.SUCCESS, message=message, data=DimeDraftRoom(**data))


@router.post(
    "/{session_id}/dime/notes",
    response_model=DimeDraftNoteResp,
    summary="Ask Dime for a note in the room: a plan, a note at the user's pick, or a recap",
    description=(
        "Starts the note and returns it `running`; it is written after the response (poll the GET, or open "
        "its conversation). With `wait` the answer comes once it is written, so a room in a tab the browser "
        "holds back hears of it at once; a note another call is having written still comes back `running`. `plan` sets the plan the draft is played to: its concessions become the room's "
        "punts, and in a real draft on a team the plan is saved to the team's notes (the Draft lab no longer "
        "asks for one). `pick` is Dime's pick for the user's next pick, the one on the clock included, read "
        "off the room's board: one player and one line on why (`pick`). One per pick, so asking again "
        "returns the one already chosen, unless another seat drafted that player first (then Dime picks "
        "again, twice at most) or the note was written before Dime chose players (then Dime chooses now). `recap` reads the room's recap and, in a real draft, saves what the season starts "
        "from and league-mates' habits to Dime's notes."
    ),
    responses={
        **_ERRORS,
        409: {"description": "A note is already being written (AI_DRAFT_BUSY), the draft is finished "
                             "(AI_DRAFT_FINISHED), no pick of the user's is left (AI_DRAFT_NO_PICK), nothing "
                             "has been drafted yet (AI_DRAFT_NO_PICKS), or the account's Dime in draft rooms "
                             "switch is off (AI_DRAFT_SWITCHED_OFF)"},
        429: {"description": "The AI desk's monthly budget is used up"},
    },
)
async def ask_dime(
    req: DimeDraftNoteReq, session: OwnedDraftSessionContext = Depends(get_basketball_session)
) -> DimeDraftNoteResp:
    started = await dime.start(session.user_id, session, req.kind)
    if req.wait:
        await dime.written(started)
    note = await dime._note(started.note_id)
    if note is None:  # the user deleted the room while Dime was still choosing
        raise NotFoundError("DRAFT_SESSION_NOT_FOUND", "Draft session not found")
    message = ("Already written for this pick" if started.task is None else
               "Note started" if note.state == dime.RUNNING else "Note written")
    return DimeDraftNoteResp(status=ApiStatus.SUCCESS, message=message, data=DimeDraftNote(**dime.note_view(note)))


@router.post(
    "/{session_id}/dime/seat",
    response_model=DimeDraftRoomResp,
    summary="Hand Dime the user's seat, or take it back",
    description=(
        "`on`: Dime drafts the user's seat to the end. In a mock the autopicker runs the other seats to "
        "the user's turn, Dime makes the pick (recorded `dime`, with its reason as a note), and so on. In a "
        "room that follows an ESPN draft nothing is sent from here: while Dime holds the seat, the room in "
        "the user's browser sends the player Dime chose to ESPN when the user is on the clock, through the "
        "Draft Tap and only with drafting switched on there. `off`: the seat is the user's again, in a mock "
        "after the pick Dime is making. Each pick is a turn on the AI desk's budget."
    ),
    responses={
        **_ERRORS,
        409: {"description": "Not a room Dime can draft in: entered by hand or imported, a live room that "
                             "has no ESPN draft yet, an auction, finished, no seat or shape set "
                             "(AI_DRAFT_NO_SEAT), or the account's Dime in draft rooms "
                             "switch is off (AI_DRAFT_SWITCHED_OFF)"},
    },
)
async def set_seat(
    req: DimeDraftSeatReq, session: OwnedDraftSessionContext = Depends(get_basketball_session)
) -> DimeDraftRoomResp:
    data = await dime.set_seat(session.user_id, session, req.on)
    message = "Dime has your seat" if req.on else "Your seat is yours again"
    return DimeDraftRoomResp(status=ApiStatus.SUCCESS, message=message, data=DimeDraftRoom(**data))


@router.post(
    "/{session_id}/dime/chat",
    response_model=AiConversationResp,
    summary="The room's Dime chat: open it, starting it if the room has none",
    description=(
        "One conversation per room (kind `room`): the AI desk's agent and tools, with the room's state (the "
        "user's next pick, their picks, the punts, Dime's pick on the board, the seat) given on every message. "
        "Returns the conversation with its turns; send messages to `/ai/conversations/{id}/turns`, each a turn "
        "on the AI desk's budget, as a chat there is. The AI desk does not list it among the chats. `fresh` "
        "starts a new one in its place (a full chat starts over)."
    ),
    responses={**_ERRORS, 409: {"description": "The account's Dime in draft rooms switch is off (AI_DRAFT_SWITCHED_OFF)"}},
)
async def open_chat(
    req: DimeDraftChatReq = Body(default_factory=DimeDraftChatReq),
    session: OwnedDraftSessionContext = Depends(get_basketball_session),
) -> AiConversationResp:
    chat_id = await dime.room_chat(session.user_id, session, fresh=req.fresh)
    data = await AgentService.detail(chat_id, session.user_id)
    return AiConversationResp(status=ApiStatus.SUCCESS, message="The room's Dime chat", data=data)
