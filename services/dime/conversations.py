"""
The AI agent's conversations and turns, usr.ai_conversations / usr.ai_turns
(migration 0032, docs/AI_AGENT_PLAN.md § 1).

Two rules hold everything else up:

- **History is append-only.** A turn's `messages` are written once, with its
  row, and every later turn replays the successful turns' messages in order,
  unedited. Claude rejects a replayed thinking block whose earlier
  history changed, and the prompt cache only reads back an unchanged prefix.
- **One turn at a time per conversation.** A turn claims its conversation
  (`busy_until`) before it starts and releases it when its row is written. A
  claim that is never released (a crashed process) lapses on its own.

While one of the user's own turns runs, the conversation's `pending` holds what
it has shown so far (migration 0060): a page that lost the turn's stream (the
user left the AI desk, reloaded, or a phone dropped the connection) reads it
there until the turn's row is written, which clears it in the same transaction.
It counts only while the claim holds.

Every function scopes by `user_id`: another user's conversation reads as missing.

A conversation's `kind` is `chat` (the user started it), `checkin` (one of
Dime's check-ins started it, services/dime/checkins.py, with its title set at
creation), `draft` (one of Dime's notes in a draft room, services/dime/draft.py) or
`room` (a draft room's Dime chat, the user's own messages beside the board; migration
0059). The AI desk lists the chats; the check-ins are listed apart, and a draft
note's conversation and a room's chat open from their room.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from peewee import fn

from core.settings import settings
from db.base import db, db_operation
from db.models.ai_conversations import AiConversation, AiProposal, AiTurn
from services.dime import spend

TITLE_LENGTH = 80
OK = "ok"
CHAT, CHECKIN, DRAFT, ROOM = "chat", "checkin", "draft", "room"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def storable(value: Any) -> Any:
    """`value` with NUL removed from every string in it, at any depth: Postgres text
    and jsonb cannot hold one, and a model can write one."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {storable(key): storable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [storable(item) for item in value]
    return value


def title_of(message: str) -> str:
    line = " ".join(message.split())
    return line if len(line) <= TITLE_LENGTH else line[: TITLE_LENGTH - 1].rstrip() + "…"


@db_operation("ai.create_conversation")
def create(user_id: int, team_id: Optional[int], *, kind: str = CHAT, title: Optional[str] = None) -> AiConversation:
    return AiConversation.create(user_id=user_id, team_id=team_id, kind=kind, title=title)


@db_operation("ai.list_conversations")
def list_for(user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """The user's chats, newest first. Check-in conversations are listed with the check-ins."""
    counts = dict(AiTurn.select(AiTurn.conversation_id, fn.COUNT(AiTurn.id))
                  .where(AiTurn.user_id == user_id)
                  .group_by(AiTurn.conversation_id)
                  .tuples())
    rows = (AiConversation.select()
            .where(AiConversation.user_id == user_id, AiConversation.kind == CHAT)
            .order_by(AiConversation.updated_at.desc(), AiConversation.id.desc())
            .limit(limit))
    return [{"conversation": row, "turns": counts.get(row.id, 0)} for row in rows]


@db_operation("ai.get_conversation")
def get(conversation_id: int, user_id: int) -> Optional[AiConversation]:
    return AiConversation.get_or_none(AiConversation.id == conversation_id, AiConversation.user_id == user_id)


@db_operation("ai.conversation_turns")
def turns_of(conversation_id: int, user_id: int) -> list[AiTurn]:
    return list(AiTurn.select()
                .where(AiTurn.conversation_id == conversation_id, AiTurn.user_id == user_id)
                .order_by(AiTurn.id))


@db_operation("ai.delete_conversation")
def delete(conversation_id: int, user_id: int) -> bool:
    """The conversation and its turns. Their spend stays in usr.ai_spend."""
    return AiConversation.delete().where(
        AiConversation.id == conversation_id, AiConversation.user_id == user_id).execute() > 0


@db_operation("ai.claim_conversation")
def claim(conversation_id: int, user_id: int, hold: timedelta,
          pending: Optional[dict[str, Any]] = None) -> bool:
    """Take the conversation for one turn. False while another turn holds it.
    `pending` is the user's turn as it starts (`pending_turn`); a check-in's or a
    draft note's turn shows none.

    The pending turn also keeps `after`, the newest turn the conversation had when
    the claim was taken: the running turn's own row is the first one after it
    (`running`). It is read once the claim is held, so it counts every turn written
    before the conversation was free, however late the request's clock was read."""
    now = _now()
    with db.atomic():
        taken = (AiConversation
                 .update(busy_until=now + hold, updated_at=now, pending=storable(pending))
                 .where(AiConversation.id == conversation_id,
                        AiConversation.user_id == user_id,
                        (AiConversation.busy_until.is_null()) | (AiConversation.busy_until < now))
                 .execute()) > 0
        if taken and pending is not None:
            after = (AiTurn.select(fn.MAX(AiTurn.id))
                     .where(AiTurn.conversation_id == conversation_id).scalar())
            (AiConversation.update(pending=AiConversation.pending.concat({"after": after or 0}))
             .where(AiConversation.id == conversation_id).execute())
    return taken


@db_operation("ai.keep_conversation")
def keep(conversation_id: int, hold: timedelta) -> bool:
    """Hold a check-in's conversation for the run that begins now, whoever's claim is on it: its start's, or
    that of a run that was cut off. False when it is gone, or while a turn of the user's own runs in it (it
    shows as `pending`): they wrote there after the last run was cut off."""
    now = _now()
    return (AiConversation.update(busy_until=now + hold, pending=None)
            .where(AiConversation.id == conversation_id,
                   AiConversation.pending.is_null() | AiConversation.busy_until.is_null()
                   | (AiConversation.busy_until < now))
            .execute()) > 0


@db_operation("ai.release_conversation")
def release(conversation_id: int, *, unless_pending: bool = False) -> None:
    """Free the conversation. `unless_pending`: but not from a turn of the user's own."""
    free = AiConversation.update(busy_until=None, pending=None).where(AiConversation.id == conversation_id)
    (free.where(AiConversation.pending.is_null()) if unless_pending else free).execute()


def pending_turn(message: str, started_at: datetime, *, status: Optional[str] = "Thinking",
                 parts: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """The running turn as a page that lost its stream shows it: the user's message,
    when it started, what the agent is doing (null while it writes) and the answer
    so far, in the stream's own parts."""
    return {"message": message, "started_at": started_at.isoformat(), "status": status, "parts": parts or []}


@db_operation("ai.turn_progress")
def save_progress(conversation_id: int, pending: dict[str, Any]) -> None:
    """The running turn as shown so far. Only while the claim holds, and only over
    this turn's own pending (the same `started_at`): a write that lands after the
    turn's row (which clears the claim), or after the next turn took the
    conversation, changes nothing. The claim's `after` is kept."""
    (AiConversation.update(pending=AiConversation.pending.concat(storable(pending)))
     .where(AiConversation.id == conversation_id,
            AiConversation.busy_until.is_null(False),
            AiConversation.busy_until > _now(),
            AiConversation.pending["started_at"] == pending["started_at"])
     .execute())


def running(row: AiConversation, turns: list[AiTurn], now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """The conversation's running turn as last saved, or None: none was saved, the
    claim lapsed (its process died), or the turn is already among `turns` (written
    between reading the conversation and reading its turns: a turn after the
    claim's `after` is that turn, since a conversation runs one at a time)."""
    pending = getattr(row, "pending", None)
    if not pending or row.busy_until is None or row.busy_until <= (now or _now()):
        return None
    after = pending.get("after")
    if not isinstance(after, int) or any(t.id > after for t in turns):
        return None
    return pending


@dataclass
class History:
    """What a new turn starts from: the replayed messages, the tool results its
    display blocks may point at, and how full the conversation is."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    results: dict[str, Any] = field(default_factory=dict)
    turns: int = 0
    context_tokens: int = 0

    @property
    def full(self) -> bool:
        return (self.turns >= settings.ai_agent_max_turns
                or self.context_tokens >= settings.ai_agent_max_context_tokens)


@db_operation("ai.conversation_history")
def history(conversation_id: int, user_id: int) -> History:
    """The successful turns, in order. A failed turn left no messages, and the
    model never saw its results, so it contributes nothing."""
    out = History()
    rows = (AiTurn.select(AiTurn.messages, AiTurn.results, AiTurn.context_tokens)
            .where(AiTurn.conversation_id == conversation_id, AiTurn.user_id == user_id,
                   AiTurn.outcome == OK, AiTurn.messages.is_null(False))
            .order_by(AiTurn.id))
    for row in rows:
        out.messages.extend(row.messages)
        out.results.update(row.results or {})
        out.turns += 1
        out.context_tokens = row.context_tokens
    return out


@db_operation("ai.record_turn")
def _insert(conversation_id: int, row: dict[str, Any], title: Optional[str], reservation_id: Optional[int],
            proposal_ids: Optional[list[int]] = None) -> int:
    with db.atomic():
        turn_id = AiTurn.insert(conversation_id=conversation_id, **row).execute()
        if reservation_id is not None:
            spend.settle_sync(reservation_id, row.get("cost_micros", 0), turn_id)
        if proposal_ids:
            # The chips this turn made belong to its row (usr.ai_proposals.turn_id)
            (AiProposal.update(turn_id=turn_id)
             .where(AiProposal.id.in_(proposal_ids), AiProposal.conversation_id == conversation_id)
             .execute())
        AiConversation.update(updated_at=_now(), busy_until=None, pending=None).where(
            AiConversation.id == conversation_id).execute()
        if title:
            # The first message names the conversation; a later one never renames it
            (AiConversation.update(title=title)
             .where(AiConversation.id == conversation_id, AiConversation.title.is_null())
             .execute())
    return turn_id


async def record(conversation_id: int, row: dict[str, Any], *, title: Optional[str] = None,
                 reservation_id: Optional[int] = None, proposal_ids: Optional[list[int]] = None) -> int:
    """Write one turn, settle its spend reservation to its cost, tie the proposals
    it made to it, and release the conversation (its `pending` with it), together:
    the next turn must not start until this one's messages are part of the history,
    and a reader sees either the running turn or the written one."""
    return await _insert(conversation_id, storable(row), title, reservation_id, proposal_ids)


@db_operation("ai.turn_comment")
def set_comment(turn_id: int, user_id: int, comment: Optional[str]) -> bool:
    return (AiTurn.update(comment=comment, comment_at=_now() if comment else None)
            .where(AiTurn.id == turn_id, AiTurn.user_id == user_id)
            .execute()) > 0


@db_operation("ai.turn_feedback")
def set_feedback(turn_id: int, user_id: int, feedback: Optional[str]) -> bool:
    return (AiTurn.update(feedback=feedback)
            .where(AiTurn.id == turn_id, AiTurn.user_id == user_id)
            .execute()) > 0
