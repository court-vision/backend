"""
What the user asks Dime to do at a time (usr.ai_asks, migration 0055; the Dime desk
redesign, step 2).

In a chat the user can ask Dime for something later: "at 6:30 tonight, check whether he
plays and swap him out if he doesn't", "Saturday morning, find me a stream for Sunday".
Dime saves it with `schedule_ask`, in the user's words and complete enough to act on alone,
and drops one with `cancel_ask`; the desk lists them (the timeline's "You asked" rows, the
chat's Scheduled block) and the user can cancel one there too. Only the user's own turns
save or cancel one: a check-in can't, so an ask never schedules another.

When an ask falls due it runs as a check-in of kind `ask` (services/dime/checkins.py): a
conversation of its own, titled with the ask, the check-in tools and bounds, the user's words
in its brief, and **one Dime turn on the check-ins budget** (the autopilot line, services/dime/
spend.py), reserved as it starts; a budget that refuses it leaves the ask skipped. Unlike a
scheduled check-in its proposals are live chips: a change on an automation at AI on the team
is sent when log_decision commits it, as in any check-in (services/dime/acting.py), and anything
else waits in its conversation as a chip the user sends. It runs on a team whose check-ins are
off too (then nothing is at AI, so every change is a chip).

A team's asks are a durable flow (Backboard row `restate-flows`; services/steps/ask_flow.py): its Ask object
on Restate, keyed by the team, stores and cancels them, holds a timer for the next one, and has
`run_team` start the ones that are due when it comes. One that finds a check-in already running on its
team waits for it (one at a time per team, as every check-in): that check-in's end tells the object to
look again, and if the word is lost (its process died) the object looks at the check-in's stale time.
One still waiting an hour past its time is missed.

An ask may carry one move, the one the user named (`move`; services/dime/ask_moves.py), and the user may let Dime
send it with a press on the desk (`approve`). Then Dime sends that move itself when the ask runs, whatever the
team's automations say, and still no other.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from peewee import JOIN
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cv_core.errors import AppError, ConflictError, NotFoundError
from cv_core.logging import get_logger
from cv_core.nba_calendar import EASTERN
from core.settings import settings
from db.base import db, db_operation
from db.models.ai_conversations import AiConversation
from db.models.autopilot import AiAsk, AiCheckin, Autopilot
from cv_core.db.models.teams import Team
from schemas.flows import TakeAsk
from services.clients import flows_client
from services.dime import ask_moves
from services.dime.ask_moves import AskMoveInput

log = get_logger("ai.asks")

SCHEDULE_ASK_NAME, CANCEL_ASK_NAME = "schedule_ask", "cancel_ask"
# The chat's block for an ask, under this key in the tool's result (agent._run_one)
ASK_KEY = "ask_block"

# The ask's own states; once started, how it went is its check-in's (`state_of`)
PENDING, STARTED, CANCELLED, MISSED, SKIPPED, FAILED = "pending", "started", "cancelled", "missed", "skipped", "failed"
# The states the desk shows: the ask's own, and its check-in's once it ran
RUNNING, DONE = "running", "done"

WHAT_MAX = 500
# Asks a team may have waiting at once, and how far ahead one may be
PER_TEAM = 10
AHEAD = timedelta(days=14)
# An ask still waiting this long past its time (the team was busy, the server was down) is missed
GRACE = timedelta(hours=1)
# An ask is saved once Restate has it, and its row comes a moment later
JUST_SAVED = "One that was just saved can take a minute to show up: try again then"
# Why an ask that fell due while the server's switch was off (AI_ENABLED, AUTOPILOT_ENABLED) closed
OFF = "off"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def et_words(at: datetime) -> str:
    """'Sun Nov 22, 6:30 PM': an instant as the user reads it, in Eastern (the brief and the tool)."""
    et = _aware(at).astimezone(EASTERN)
    return f"{et.strftime('%a %b')} {et.day}, {et.strftime('%I:%M %p').lstrip('0')}"


# ------------------------------- the tools ------------------------------- #


class ScheduleAskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team_id: int = Field(..., gt=0, lt=2**31)
    at: datetime
    what: str = Field(..., min_length=3, max_length=WHAT_MAX)
    move: Optional[AskMoveInput] = None

    @field_validator("what")
    @classmethod
    def _clean(cls, value: str) -> str:
        text = " ".join(value.replace("\x00", "").split())
        if len(text) < 3:
            raise ValueError("write what to do")
        return text

    @field_validator("at")
    @classmethod
    def _eastern(cls, value: datetime) -> datetime:
        # A wall time without an offset is Eastern, the clock the prompt and the tools speak (EASTERN is a
        # pytz zone: localize, never replace, or the offset is its 1883 one)
        return EASTERN.localize(value) if value.tzinfo is None else value


class CancelAskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    team_id: int = Field(..., gt=0, lt=2**31)
    ask_id: int = Field(..., gt=0)


SCHEDULE_ASK: dict[str, Any] = {
    "name": SCHEDULE_ASK_NAME,
    "description": (
        "Save something the user asks you to do later, at a time they name (today or another day, up to two "
        "weeks ahead). At that time you run it as a check-in of its own, with their words as its brief, and "
        "until then the user sees it on the AI desk. Use it only when the user asks for something at a time "
        "(\"at 6:30 tonight check whether he plays\", \"Saturday morning find me a stream for Sunday\"); what "
        "they want now, you do now. at: when, in Eastern time (2026-11-22T18:30, or with an offset). what: what "
        "to do, complete enough to act on alone, since you won't have this chat then: name the team's players, "
        "the condition and what to do either way. move: the one move it comes down to, when the user "
        "named the players; two moves are two asks. Each ask runs one of your turns on the check-ins budget. When "
        "it runs, a change on an automation at AI on the team is sent as in a check-in, and so is the `move` once the "
        "user has let you; anything else is a chip the user sends. Tell the user the time back in Eastern, with ET "
        "after it every time you write it, and do what the answer's `note` says. A team holds 10 asks waiting at most. "
        "Only in the user's own turn, never in a check-in."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": {"type": "integer", "description": "The team it is about: one of the user's team_ids"},
            "at": {"type": "string",
                   "description": "When to do it, Eastern: 2026-11-22T18:30 (or 2026-11-22T18:30:00-05:00)"},
            "what": {"type": "string", "minLength": 3, "maxLength": WHAT_MAX,
                     "description": "What to do, in a sentence or two, complete on its own"},
            "move": ask_moves.SCHEMA,
        },
        "required": ["team_id", "at", "what"],
        "additionalProperties": False,
    },
}

CANCEL_ASK: dict[str, Any] = {
    "name": CANCEL_ASK_NAME,
    "description": (
        "Cancel one of the user's asks that hasn't run yet, when they ask you to. get_automations lists the "
        "team's waiting asks under asks, with their ask_id. Only in the user's own turn, never in a check-in."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "team_id": {"type": "integer", "description": "The ask's team: one of the user's team_ids"},
            "ask_id": {"type": "integer", "description": "From schedule_ask's result or get_automations' asks"},
        },
        "required": ["team_id", "ask_id"],
        "additionalProperties": False,
    },
}

# Appended after the steering tools in the AI desk's and a check-in conversation's lists (agent.py), never
# reordered: the lists are a cached prefix
ASK_TOOLS: list[dict[str, Any]] = [SCHEDULE_ASK, CANCEL_ASK]
ASK_TOOL_NAMES = frozenset(t["name"] for t in ASK_TOOLS)


# ------------------------------- the rows ------------------------------- #


def _joined():
    """The asks, each with the check-in that ran it (`ci`) and its team's automations (`pilot`)."""
    return (AiAsk.select(AiAsk, AiCheckin, Autopilot)
            .join(AiCheckin, JOIN.LEFT_OUTER, on=(AiAsk.checkin_id == AiCheckin.id), attr="ci")
            .switch(AiAsk)
            .join(Autopilot, JOIN.LEFT_OUTER, on=(AiAsk.team_id == Autopilot.team_id), attr="pilot"))


def _checkin_of(row: AiAsk) -> Optional[AiCheckin]:
    ci = getattr(row, "ci", None)
    return ci if ci is not None and getattr(ci, "id", None) is not None else None


@db_operation("ai.ask_next_id")
def _next_id() -> int:
    """The id the ask will have, taken before anything is written, so that its write is an upsert."""
    return int(db.execute_sql("SELECT nextval(pg_get_serial_sequence('usr.ai_asks', 'id'))").fetchone()[0])


@db_operation("ai.ask_admit")
def admit(team_id: int, req: TakeAsk, now: datetime) -> Optional[AiAsk]:
    """Save the ask under its id (already there: the step ran before), or None when the team is gone. The user has been told
    that it is saved, so nothing else refuses it: one more than `PER_TEAM`, saved from two chats at once, does no harm."""
    with db.atomic():
        stored = AiAsk.get_or_none(AiAsk.id == req.ask_id)
        if stored is not None:
            return stored
        if Team.get_or_none(Team.team_id == team_id) is None:
            return None
        fields = _fields(team_id, req, now)
        if not AiConversation.select().where(AiConversation.id == req.conversation_id).exists():
            fields["conversation_id"] = None    # deleted since, which an ask outlives
        return AiAsk.create(**fields)


def _fields(team_id: int, req: TakeAsk, now: datetime) -> dict[str, Any]:
    return dict(id=req.ask_id, user_id=req.user_id, team_id=team_id, conversation_id=req.conversation_id, what=req.what,
                due_at=req.due_at, move=req.move, state=PENDING, created_at=now, updated_at=now)


@db_operation("ai.ask_as_sent")
def _as_sent(team_id: int, req: TakeAsk, now: datetime) -> AiAsk:
    """The ask as it is stored (`get`), which may take a moment yet."""
    row = AiAsk(**_fields(team_id, req, now))
    row.pilot = Autopilot.get_or_none(Autopilot.team_id == team_id)
    return row


@db_operation("ai.ask_get")
def get(ask_id: int, user_id: Optional[int] = None) -> Optional[AiAsk]:
    query = _joined().where(AiAsk.id == ask_id)
    if user_id is not None:
        query = query.where(AiAsk.user_id == user_id)
    return query.first()


@db_operation("ai.ask_close")
def close(ask_id: int, state: str, reason: Optional[str], now: datetime) -> bool:
    """A waiting ask closed without running (cancelled, missed, skipped, failed): one conditional write, so
    only a waiting one moves."""
    return (AiAsk.update(state=state, reason=reason, updated_at=now)
            .where(AiAsk.id == ask_id, AiAsk.state == PENDING).execute()) > 0


@db_operation("ai.ask_approve")
def _set_approval(ask_id: int, approved_at: Optional[datetime], now: datetime) -> bool:
    """The user lets Dime send the ask's move (or no longer does): only while it waits."""
    return (AiAsk.update(approved_at=approved_at, updated_at=now)
            .where(AiAsk.id == ask_id, AiAsk.state == PENDING, AiAsk.move.is_null(False)).execute()) > 0


@db_operation("ai.ask_take")
def take(ask_id: int, checkin_id: int, now: datetime) -> bool:
    """The check-in that runs the ask takes it (checkins._start): one conditional write, so a cancel or
    another start that got there first wins and this check-in stands down."""
    return (AiAsk.update(state=STARTED, checkin_id=checkin_id, updated_at=now)
            .where(AiAsk.id == ask_id, AiAsk.state == PENDING).execute()) > 0


@db_operation("ai.asks_waiting")
def waiting_of(team_id: int) -> list[AiAsk]:
    """The team's waiting asks, soonest first (at most `PER_TEAM`)."""
    return list(AiAsk.select().where(AiAsk.team_id == team_id, AiAsk.state == PENDING)
                .order_by(AiAsk.due_at, AiAsk.id))


@db_operation("ai.asks_of_team")
def _of_team(user_id: int, team_id: int, since: datetime) -> tuple[list[AiAsk], list[AiAsk]]:
    """The team's waiting asks, soonest first, and the others due since `since`, latest first."""
    base = _joined().where(AiAsk.user_id == user_id, AiAsk.team_id == team_id)
    waiting = list(base.where(AiAsk.state == PENDING).order_by(AiAsk.due_at, AiAsk.id))
    recent = list(_joined().where(AiAsk.user_id == user_id, AiAsk.team_id == team_id, AiAsk.state != PENDING,
                                  AiAsk.due_at >= since)
                  .order_by(AiAsk.due_at.desc(), AiAsk.id.desc()).limit(10))
    return waiting, recent


@db_operation("ai.asks_of_day")
def _of_day(user_id: int, team_id: int, start: datetime, end: datetime) -> list[AiAsk]:
    """The team's asks due in [start, end) that never ran (waiting, cancelled, missed, ...): the ones
    that ran are their check-ins."""
    return list(_joined().where(AiAsk.user_id == user_id, AiAsk.team_id == team_id, AiAsk.due_at >= start,
                                AiAsk.due_at < end, AiAsk.state != STARTED)
                .order_by(AiAsk.due_at, AiAsk.id))


@db_operation("ai.asks_of_checkins")
def _of_checkins(checkin_ids: list[int]) -> dict[int, AiAsk]:
    if not checkin_ids:
        return {}
    return {a.checkin_id_id: a for a in _joined().where(AiAsk.checkin_id.in_(checkin_ids))}


@db_operation("ai.asks_by_id")
def _by_ids(ask_ids: list[int], user_id: int) -> dict[int, AiAsk]:
    if not ask_ids:
        return {}
    return {a.id: a for a in _joined().where(AiAsk.id.in_(ask_ids), AiAsk.user_id == user_id)}


# ------------------------------- the views ------------------------------- #


def state_of(row: AiAsk, checkin: Optional[AiCheckin]) -> str:
    """What the desk shows: the ask's own state, or once it ran, its check-in's (running, done, failed)."""
    if row.state != STARTED:
        return row.state
    if checkin is None:
        return DONE
    return checkin.state if checkin.state in (RUNNING, DONE, FAILED) else DONE


def view(row: AiAsk, checkin: Optional[AiCheckin] = None) -> dict[str, Any]:
    """An ask as the desk shows it (an `AiAskView`). `checkin` is the one that ran it, if it ran; left out,
    the row's own join is read."""
    ci = checkin if checkin is not None else _checkin_of(row)
    return {
        "ask_id": row.id,
        "team_id": row.team_id_id,
        "what": row.what,
        "due_at": _aware(row.due_at),
        "state": state_of(row, ci),
        "reason": row.reason,
        "created_at": _aware(row.created_at),
        "asked_in": row.conversation_id_id,
        "checkin_id": row.checkin_id_id,
        "conversation_id": ci.conversation_id_id if ci is not None else None,
        "move": _move_view(row),
    }


def _move_view(row: AiAsk) -> Optional[dict[str, Any]]:
    """The move the ask carries, as the desk shows it (an `AiAskMove`)."""
    if not row.move:
        return None
    return {"summary": ask_moves.summary(row.move), "date": row.move["date"], "approved": row.approved_at is not None,
            "automatic": ask_moves.automatic(row.move, getattr(row, "pilot", None))}


def block_of(v: dict[str, Any]) -> dict[str, Any]:
    """The chat's block for an ask (an `AiAskBlock` once agent._run_one gives it its id), JSON-ready: it is
    stored with the turn."""
    return {"ask_id": v["ask_id"], "team_id": v["team_id"], "what": v["what"], "due_at": v["due_at"].isoformat(),
            "state": v["state"], "reason": v["reason"], "checkin_id": v["checkin_id"],
            "conversation_id": v["conversation_id"], "move": v["move"]}


def _for_model(v: dict[str, Any]) -> dict[str, Any]:
    out = {"ask_id": v["ask_id"], "team_id": v["team_id"], "at_et": f"{et_words(v['due_at'])} ET", "what": v["what"],
           "state": v["state"]}
    return {**out, "move": v["move"]} if v["move"] is not None else out


# ------------------------------- what Dime calls ------------------------------- #

NEEDS_THE_PRESS = ("The user hasn't approved the move yet. Tell them to press \"Let Dime send it\" under this ask on the "
                   "AI desk, and that without it the move waits for them as a chip at that time")


def _user_turn_only(checkin_id: Optional[int], what: str) -> None:
    if checkin_id is not None:
        raise AppError("AI_ASK_NOT_HERE", f"Only the user {what} an ask, in their own turn; this is a check-in")


async def schedule(user_id: int, conversation_id: Optional[int], checkin_id: Optional[int], team: Any,
                   args: ScheduleAskInput, league_info: Any = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """Save the ask (the caller checked the team is the user's, and read its league for one with a move).
    Returns the model's view, with the chat's block under `ASK_KEY`."""
    team_id = team.team_id
    _user_turn_only(checkin_id, "saves")
    if conversation_id is None:
        raise AppError("AI_NO_CONVERSATION", "An ask can only be saved inside a conversation")
    if not (settings.ai_enabled and settings.autopilot_enabled):
        raise AppError("AI_ASKS_OFF", "Dime's check-ins are switched off on the server, so an ask wouldn't run; "
                                      "tell the user")
    now = now or _now()
    at = args.at.astimezone(timezone.utc).replace(second=0, microsecond=0)
    if at <= now:
        raise AppError("AI_ASK_INVALID", f"{et_words(at)} ET has passed (it's {et_words(now)} ET now): do it now, "
                                         "or pick a later time")
    if at > now + AHEAD:
        raise AppError("AI_ASK_INVALID", "An ask can be at most two weeks ahead")
    move = await ask_moves.check(team, league_info, args.move, at) if args.move is not None else None
    if len(await waiting_of(team_id)) >= PER_TEAM:
        raise AppError("AI_ASK_LIMIT", f"This team already has {PER_TEAM} asks waiting: the user can cancel one "
                                       "on the AI desk, or you can with cancel_ask")
    req = TakeAsk(ask_id=await _next_id(), user_id=user_id, conversation_id=conversation_id, what=args.what, due_at=at,
                  move=move)
    from services.steps import ask_flow
    try:
        await ask_flow.schedule(team_id, req)
    except flows_client.FlowsUnavailable as exc:
        if not exc.maybe_taken:
            raise
        raise AppError("AI_ASK_UNSURE", "The scheduler didn't answer, so the ask may be saved or not. Don't save it again: "
                                        "tell the user to look on the AI desk in a minute, and to ask again if it isn't "
                                        "there") from exc
    row = await _as_sent(team_id, req, now)
    v = view(row)
    log.info("ai_ask_saved", ask_id=row.id, team_id=team_id, due_at=at.isoformat(), move=v["move"] is not None)
    out = {**_for_model(v), "saved": True, "now_et": f"{et_words(now)} ET", ASK_KEY: block_of(v)}
    return {**out, "note": NEEDS_THE_PRESS} if v["move"] is not None and not v["move"]["automatic"] else out


async def cancel_from_chat(user_id: int, checkin_id: Optional[int], team_id: int,
                           args: CancelAskInput) -> dict[str, Any]:
    _user_turn_only(checkin_id, "cancels")
    row = await get(args.ask_id, user_id)
    if row is None or row.team_id_id != team_id:
        raise AppError("AI_ASK_NOT_FOUND", f"Ask {args.ask_id} isn't one of this team's. {JUST_SAVED}")
    v = await _cancel(row)
    return {**_for_model(v), "cancelled": v["state"] == CANCELLED, ASK_KEY: block_of(v)}


async def _cancel(row: AiAsk) -> dict[str, Any]:
    if row.state != PENDING:
        raise ConflictError("AI_ASK_CLOSED", f"That ask is {state_of(row, _checkin_of(row))} already, so there is "
                                             "nothing to cancel")
    from services.steps import ask_flow
    if not await ask_flow.cancel(row.team_id_id, row.id):
        # It started (or closed) between the read and the write
        fresh = await get(row.id)
        raise ConflictError("AI_ASK_CLOSED", f"That ask is {state_of(fresh, _checkin_of(fresh)) if fresh else 'gone'} "
                                             "already, so there is nothing to cancel")
    fresh = await get(row.id)
    return view(fresh if fresh is not None else row)


# ------------------------------- the desk ------------------------------- #


async def team_asks(user_id: int, team_id: int, now: Optional[datetime] = None) -> dict[str, Any]:
    """The team's waiting asks, soonest first, and the ones due in the last day, latest first (an
    `AiAsksData`). The caller checked the team is the user's."""
    now = now or _now()
    waiting, recent = await _of_team(user_id, team_id, now - timedelta(days=1))
    return {"team_id": team_id, "waiting": [view(a) for a in waiting], "recent": [view(a) for a in recent]}


async def cancel(user_id: int, ask_id: int) -> dict[str, Any]:
    """The user cancels a waiting ask from the desk."""
    row = await get(ask_id, user_id)
    if row is None:
        raise NotFoundError("AI_ASK_NOT_FOUND", f"Ask not found. {JUST_SAVED}")
    return await _cancel(row)


async def approve(user_id: int, ask_id: int, approved: bool, now: Optional[datetime] = None) -> dict[str, Any]:
    """The user lets Dime send the move their ask names, or takes that back, while the ask waits."""
    now = now or _now()
    row = await get(ask_id, user_id)
    if row is None:
        raise NotFoundError("AI_ASK_NOT_FOUND", f"Ask not found. {JUST_SAVED}")
    if not row.move:
        raise ConflictError("AI_ASK_NO_MOVE", "That ask names no move, so there is nothing to approve")
    if not await _set_approval(ask_id, now if approved else None, now):
        fresh = await get(ask_id) or row
        raise ConflictError("AI_ASK_CLOSED", f"That ask is {state_of(fresh, _checkin_of(fresh))} already, so this "
                                             "changes nothing")
    log.info("ai_ask_approved", ask_id=ask_id, team_id=row.team_id_id, approved=approved)
    return view(await get(ask_id) or row)


async def of_day(user_id: int, team_id: int, start: datetime, end: datetime) -> list[dict[str, Any]]:
    return [view(a, None) for a in await _of_day(user_id, team_id, start, end)]


async def of_checkins(checkin_ids: list[int]) -> dict[int, dict[str, Any]]:
    return {cid: view(a) for cid, a in (await _of_checkins(checkin_ids)).items()}


async def waiting_for_model(team_id: int, user_id: int) -> list[dict[str, Any]]:
    """The team's waiting asks as get_automations lists them."""
    waiting, _ = await _of_team(user_id, team_id, _now())
    return [_for_model(view(a)) for a in waiting]


def _is_ask(part: dict[str, Any]) -> bool:
    return part.get("kind") == "block" and isinstance(part.get("block"), dict) and part["block"].get("type") == "ask"


async def refresh_history(history: list[list[dict[str, Any]]], user_id: int) -> list[list[dict[str, Any]]]:
    """A conversation's turns with each ask block as it stands now (cancelled, ran, ...). One read covers
    every turn."""
    ids = sorted({p["block"].get("ask_id") for parts in history for p in parts if _is_ask(p)} - {None})
    if not ids:
        return history
    rows = await _by_ids(ids, user_id)

    def refresh(part: dict[str, Any]) -> dict[str, Any]:
        row = rows.get(part["block"].get("ask_id")) if _is_ask(part) else None
        if row is None:
            return part
        return {**part, "block": {**part["block"], **block_of(view(row))}}
    return [[refresh(p) for p in parts] for parts in history]


# ------------------------------- running them ------------------------------- #


async def run_one(row: AiAsk, now: datetime) -> Optional[int]:
    """Start the due ask's check-in: its id, or None when the team has one running (the ask waits for the
    next look) or the ask closed instead (missed, skipped, failed)."""
    from services.dime import checkins
    if _aware(row.due_at) < now - GRACE:
        await close(row.id, MISSED, "late", now)
        return None
    team_id, user_id = row.team_id_id, row.user_id_id
    if not checkins.allowed(team_id, user_id) or not await checkins._owns(team_id, user_id):
        await close(row.id, SKIPPED, "not_allowed", now)
        return None
    try:
        return await checkins.start_ask(row, now)
    except AppError as exc:
        if exc.error_code == "AI_AUTOPILOT_BUDGET_REACHED":
            await close(row.id, SKIPPED, "budget", now)
            return None
        log.exception("ai_ask_start_failed", ask_id=row.id, team_id=team_id)
        await close(row.id, FAILED, "start_failed", now)
        return None
    except Exception:
        log.exception("ai_ask_start_failed", ask_id=row.id, team_id=team_id)
        await close(row.id, FAILED, "start_failed", now)
        return None


async def run_team(team_id: int, now: Optional[datetime] = None) -> dict[str, Any]:
    """Start the team's oldest ask that is due (one at a time: a second would find the first running), and
    close the ones past their grace as missed. With the server's switch off (AI_ENABLED,
    AUTOPILOT_ENABLED) a due one is closed skipped (`off`), since nothing would start it later.

    A check-in that died with its process still counts as running until it is swept, so the team's is
    swept first: this may be the look at its stale time."""
    from services.dime import checkins
    now = now or _now()
    out: dict[str, Any] = {"off": not (settings.ai_enabled and settings.autopilot_enabled), "started": [],
                           "waiting": 0, "closed": 0}
    due = [row for row in await waiting_of(team_id) if _aware(row.due_at) <= now]
    if not due:
        return out
    if out["off"]:
        for row in due:
            out["closed"] += bool(await close(row.id, SKIPPED, OFF, now))
        return out
    for dead in await checkins.sweep_team(team_id, now):
        await checkins._look_again(team_id, dead)
    failed: list[int] = []
    for row in due:
        if out["started"] and _aware(row.due_at) >= now - GRACE:
            out["waiting"] += 1    # its turn comes when the check-in just started ends
            continue
        try:
            checkin_id = await run_one(row, now)
        except Exception:
            log.exception("ai_ask_run_failed", ask_id=row.id)
            failed.append(row.id)
            continue
        if checkin_id is not None:
            out["started"].append({"ask_id": row.id, "team_id": team_id, "checkin_id": checkin_id})
            log.info("ai_ask_started", ask_id=row.id, team_id=team_id, checkin_id=checkin_id)
            continue
        fresh = await get(row.id)
        if fresh is not None and fresh.state == PENDING:
            out["waiting"] += 1
        else:
            out["closed"] += 1
    log.info("ai_asks_looked", team_id=team_id, due=len(due), started=len(out["started"]), waiting=out["waiting"],
             closed=out["closed"], failed=failed)
    if failed:
        # The step fails, and the Ask object looks again shortly (the asks that started wait no longer)
        raise RuntimeError(f"Couldn't run ask(s) {failed}")
    return out


async def next_look(team_id: int, now: datetime) -> Optional[datetime]:
    """When the team's asks are looked at next: the soonest one's time. One that is due already waits for
    the check-in running on the team, whose end says so sooner (`ask_flow.freed`), so its stale time;
    with none running, a minute on."""
    from services.dime import checkins
    waiting = await waiting_of(team_id)
    if not waiting:
        return None
    soonest = _aware(waiting[0].due_at)
    if soonest > now:
        return soonest
    running = await checkins.running_on(team_id)
    if running is not None and running.stale_at is not None and _aware(running.stale_at) > now:
        return _aware(running.stale_at)
    return now + timedelta(minutes=1)
