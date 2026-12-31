"""
The AI agent's turn: one user message in a conversation, answered with the
tools and streamed as it happens (docs/AI_AGENT_PLAN.md § 1).

A turn is a bounded tool loop:

- **History.** The request is the conversation's earlier successful turns,
  replayed verbatim (services/dime/conversations.py), plus this turn's messages.
  Nothing earlier is ever edited, so the prompt cache reads it back and Claude
  accepts the thinking blocks in it.
- **Bounds.** At most `ai_agent_max_model_calls` model calls, and once the turn
  has spent `ai_agent_turn_max_usd` its next call is its last. The last call is
  made with `tool_choice: none`. At most `ai_agent_max_tool_calls` lookups: past
  that a lookup is refused, but the tools that record or show the answer
  (`ANSWER_TOOL_NAMES`) still run, so what the turn read is never wasted. A model
  that ends without a word is asked for its answer once more, under the same
  spend limit.
- **Streaming.** Prose streams as the model writes it; tool calls and the
  model's progress notes become status lines; display tools become blocks (a
  table, a chart or a place in the app) once the server has built them. Events go on a queue the route drains as SSE.
- **Detached.** The turn runs in its own task. A client that disconnects stops
  hearing it, not running it: the tokens are already being spent, and the turn
  must still be written so the conversation stays whole.

Every turn writes one usr.ai_turns row, failed or not (a failed turn can
still have cost money), and logs one `ai_turn` line.

A draft note (services/dime/draft.py) is the same again, started from a draft room:
the server's brief (with the room's board already read), the draft tool list
(`set_draft_plan` and `draft_pick` added) and a short leash (`Limits.draft`).

A check-in (services/dime/checkins.py) is the same turn started by the server
instead of the user: its opening message is the server's brief, it runs with
the check-in's tool list (the agent's plus `log_decision`) and its own bounds
(`Limits.checkin`), and its proposals are stored in shadow. Every turn of a
check-in's conversation uses that tool list, so its replayed history always
matches the tools it was written with.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Union

import anthropic
from anthropic.types import ToolUseBlock

from cv_core.errors import AppError, ProviderError
from cv_core.logging import get_logger
from cv_core.nba_calendar import EASTERN, nba_date_et
from core.settings import settings
from core.tracing import timed
from schemas.ai import (
    AI_TURN_EVENTS, AiToolCall, AiTurnDone, AiTurnError, AiTurnSpend, AiTurnStatus, AiTurnText,
)
from services.dime import checkin_board, conversations, memory, proposals, spend
from services.dime.asks import ASK_KEY, ASK_TOOL_NAMES, ASK_TOOLS
from services.clients.anthropic_client import get_client
from services.dime.decisions import DECISION_KEY, LOG_DECISION_NAME
from services.dime.display import (
    DISPLAY_TOOL_NAMES, SHOW_CHART, SHOW_PLACE, SHOW_TABLE, DisplayError, show_chart, show_place, show_table,
)
from services.dime.prompts import AGENT_PROMPT
from services.dime.proposals import CHIP_KEY
from services.dime.service import (
    FALLBACK_BETA, _names_in, _Run, _season_line, _served_content, map_sdk_error, record_call,
)
from services.dime.tools import (
    AGENT_TOOL_NAMES, AGENT_TOOLS, CHECKIN_BOARD_NAME, CHECKIN_BOARD_TOOLS, CHECKIN_ONLY_TOOLS, CHECKIN_TOOL_NAMES,
    DRAFT_ONLY_TOOLS, DRAFT_TOOL_NAMES,
    LEAGUE_ENGINE_TOOL_NAMES, LEAGUE_ENGINE_TOOLS, PICKUP_TOOL_NAMES, PICKUP_TOOLS, PLAYER_CARD_TOOL_NAMES,
    PLAYER_CARD_TOOLS, SIGNAL_TOOL_NAMES, SIGNAL_TOOLS, STEERING_TOOLS, ToolContext, ToolOutcome, in_eastern,
    list_my_teams, run_tool,
)

# Progress notes between tool calls come back as `thinking` blocks;
# "updates" returns a short summary of each one and keeps the reasoning hidden.
UPDATES_BETA = "thinking-display-updates-2026-08-18"
# A replayed thinking block whose history no longer matches (the tools or the
# prompt changed in a deploy since the conversation began) is dropped, and the
# conversation carries on without that reasoning, instead of the turn failing.
BINDING_BETA = "thinking-binding-controls-2026-08-01"
THINKING = {"type": "adaptive", "display": "updates", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
MAX_TOKENS = 32_000  # per call: thinking counts toward it, and a cut-off answer is a failed turn
BUDGET_SPENT = ("Not run: this turn's lookups are used up. Decide with what you have: the tools that record or show "
                "your answer still work.")
ANSWERS_SPENT = "Not run: this turn has recorded all it can. Write your answer."
ANSWER_NOW = ("Your last reply was empty, and no more tools can run in this turn. Write your answer now, with what "
              "you have.")
# Dime's steering tools (steer, set_lane, cancel_pickup) come after the display tools
_STEERING: list[dict[str, Any]] = STEERING_TOOLS
_STEERING_NAMES = frozenset(t["name"] for t in _STEERING)
_BASE: list[dict[str, Any]] = [*AGENT_TOOLS, SHOW_TABLE, SHOW_CHART, SHOW_PLACE, *_STEERING]
# The user's asks (schedule_ask, cancel_ask; services/dime/asks.py) come after those in the AI desk's list and
# a check-in conversation's, so every list keeps the prefix it had before them. The Team desk's league engine
# (get_league_outlook, test_move, find_trades; services/dime/league_engine.py) comes last, in the AI desk's list
# only: a check-in's list, written fresh on every run, stays the size it was. The audit's next three reads
# (get_ownership_trends, get_injury_beneficiaries, get_bench_points; services/dime/signals.py) follow, the same way.
# get_players (services/dime/player_cards.py) comes after them in the AI desk's list and a check-in's, so a turn that
# weighs several players makes one lookup, and weigh_pickups (services/dime/pickups.py) ends both; a check-in's
# board (services/dime/checkin_board.py) follows in its own list
TOOLS: list[dict[str, Any]] = [*_BASE, *ASK_TOOLS, *LEAGUE_ENGINE_TOOLS, *SIGNAL_TOOLS, *PLAYER_CARD_TOOLS,
                               *PICKUP_TOOLS]
ALLOWED = (AGENT_TOOL_NAMES | _STEERING_NAMES | ASK_TOOL_NAMES | LEAGUE_ENGINE_TOOL_NAMES | SIGNAL_TOOL_NAMES
           | PLAYER_CARD_TOOL_NAMES | PICKUP_TOOL_NAMES)
# A check-in's conversation: the same tools, then the check-in's own, appended so the
# rest of the prefix is the AI desk's
CHECKIN_TOOLS: list[dict[str, Any]] = [*_BASE, *CHECKIN_ONLY_TOOLS, *ASK_TOOLS, *PLAYER_CARD_TOOLS, *PICKUP_TOOLS,
                                       *CHECKIN_BOARD_TOOLS]
CHECKIN_ALLOWED = (CHECKIN_TOOL_NAMES | _STEERING_NAMES | ASK_TOOL_NAMES | PLAYER_CARD_TOOL_NAMES | PICKUP_TOOL_NAMES
                   | {CHECKIN_BOARD_NAME})
# The check-in's own turn, which starts from its board (services/dime/checkin_board.py), is offered only the tools
# a check-in uses: its list is written to the prompt cache on nearly every run. Left out are the ones that show
# something to a user who isn't there or find a place in the app, the draft's, the asks' (only a user's turn may
# save one), and the reads the board or get_players stands in for. When the user writes in its conversation
# later, that turn has the whole list again
_NOT_IN_A_RUN = (DISPLAY_TOOL_NAMES | ASK_TOOL_NAMES | {
    "find_in_app", "get_draft_board", "get_draft_rooms", "get_draft_room", "get_draft_recap", "get_draft_market",
    "get_market_movement", "get_projections", "get_my_teams", "get_player_stats", "get_player_status",
    "get_scheduled_pickups", "get_free_agents", "get_league_activity", "query_stats",
})
CHECKIN_RUN_TOOLS: list[dict[str, Any]] = [t for t in CHECKIN_TOOLS if t["name"] not in _NOT_IN_A_RUN]
CHECKIN_RUN_ALLOWED = CHECKIN_ALLOWED - _NOT_IN_A_RUN
# A draft note's conversation (services/dime/draft.py): the same tools, then the room's plan and the
# mock seat's pick, appended the same way (no asks: a draft note answers at the pick)
DRAFT_TOOLS: list[dict[str, Any]] = [*_BASE, *DRAFT_ONLY_TOOLS]
DRAFT_ALLOWED = DRAFT_TOOL_NAMES | _STEERING_NAMES

# The tools that record or show what a turn decided. Every other tool is a lookup, and only lookups count
# toward a turn's lookup limit: a model that reads a lot in one step (Opus 5.6 made 33 to 41 calls in its first
# three) must still be able to log its call, propose its move or make its pick. They have the same limit of their own
ANSWER_TOOL_NAMES = (DISPLAY_TOOL_NAMES | _STEERING_NAMES | ASK_TOOL_NAMES
                     | (memory.MEMORY_TOOL_NAMES - {memory.RECALL_NAME})
                     | frozenset(t["name"] for t in DRAFT_ONLY_TOOLS)
                     | {LOG_DECISION_NAME, proposals.PROPOSE_MOVE_NAME, proposals.PROPOSE_LINEUP_NAME})

# What the user sees while a tool runs
STATUS: dict[str, str] = {
    "search_players": "Looking up players",
    "get_player_stats": "Reading player stats",
    "get_player_status": "Checking injury reports",
    "get_players": "Reading up on the players",
    "weigh_pickups": "Weighing pickups",
    CHECKIN_BOARD_NAME: "Reading the team",
    "get_my_teams": "Reading your teams",
    "get_matchup": "Reading your matchup",
    "get_free_agents": "Reading free agents",
    "get_game_log": "Reading box scores",
    "get_scheduled_pickups": "Reading your scheduled pickups",
    "get_projections": "Reading projections",
    "get_draft_market": "Reading the draft market",
    "get_market_movement": "Reading draft market moves",
    "get_schedule": "Reading the schedule",
    "get_draft_rooms": "Reading your draft rooms",
    "get_draft_room": "Reading the draft room",
    "query_stats": "Computing stats",
    "project_matchup": "Projecting the matchup",
    "plan_streams": "Planning streams",
    "propose_move": "Checking the move",
    "get_lineup": "Reading your lineup",
    "propose_lineup": "Checking the lineup",
    "find_in_app": "Looking through the app",
    "recall": "Reading its notes",
    "remember": "Making a note",
    "revise": "Updating a note",
    "forget": "Retiring a note",
    "get_move_outcomes": "Checking how moves went",
    "get_league": "Reading the league",
    "get_league_activity": "Reading the league's moves",
    "get_league_outlook": "Projecting the league",
    "test_move": "Testing the move against the league",
    "find_trades": "Looking for trades",
    "get_ownership_trends": "Reading who managers are adding",
    "get_injury_beneficiaries": "Reading who gains from injuries",
    "get_bench_points": "Reading your past lineups",
    "get_draft_board": "Reading the draft board",
    "get_automations": "Reading what the automations will do",
    "get_decisions": "Reading its earlier calls",
    "log_decision": "Logging a call",
    "get_player_news": "Reading the news",
    "get_news": "Reading the news",
    "get_draft_recap": "Reading the draft recap",
    "set_draft_plan": "Setting the draft plan",
    "draft_pick": "Making the pick",
    "recommend_pick": "Choosing a pick",
    "steer": "Checking the holds",
    "set_lane": "Checking the lane change",
    "cancel_pickup": "Checking the pickup",
    "show_table": "Building a table",
    "show_chart": "Drawing a chart",
    "show_place": "Pointing out where",
    "schedule_ask": "Saving it for later",
    "cancel_ask": "Cancelling the ask",
}


@dataclass(frozen=True)
class Limits:
    """One turn's bounds: model calls, lookups (and, apart from them, as many answer tools), wall
    clock, and the spend past which its next model call is its last."""

    model_calls: int
    tool_calls: int
    timeout_seconds: float
    max_usd: float

    @classmethod
    def chat(cls) -> "Limits":
        return cls(settings.ai_agent_max_model_calls, settings.ai_agent_max_tool_calls,
                   settings.ai_agent_turn_timeout_seconds, settings.ai_agent_turn_max_usd)

    @classmethod
    def checkin(cls) -> "Limits":
        """A check-in reads far more than a chat answer (memory, the automations, the board, the
        matchup, the ledger) and nobody waits on it, so it gets more steps and more time. The
        spend ceiling is the same."""
        return cls(settings.autopilot_checkin_max_model_calls, settings.autopilot_checkin_max_tool_calls,
                   settings.autopilot_checkin_timeout_seconds, settings.ai_agent_turn_max_usd)

    @classmethod
    def draft(cls) -> "Limits":
        """A draft note answers one question with the board already in its brief, while the user waits
        at the pick, so it gets fewer steps than a chat answer and a shorter clock."""
        return cls(settings.dime_draft_max_model_calls, settings.dime_draft_max_tool_calls,
                   settings.dime_draft_timeout_seconds, settings.ai_agent_turn_max_usd)


@dataclass(frozen=True)
class TurnResult:
    turn_id: Optional[int]
    outcome: str
    cost: int


@dataclass
class Turn:
    """One turn's state: what it appended, what it showed, what it found."""

    conversation_id: int
    user_id: int
    message: str
    history: conversations.History
    # The frontend build the user has open (find_in_app reads its app map)
    build: Optional[str] = None
    # The spend reserved for this turn (usr.ai_spend), settled when it is written
    reservation_id: Optional[int] = None
    # The tools it may call: the AI desk's, or a check-in conversation's
    tools: list[dict[str, Any]] = field(default_factory=lambda: TOOLS)
    allowed: frozenset[str] = ALLOWED
    # The check-in this turn is (usr.ai_checkins): its proposals are shadow, and it logs decisions
    checkin_id: Optional[int] = None
    # Which run of it (usr.ai_checkins.runs): once a later one has begun, this one decides nothing more
    checkin_run: int = 0
    # A check-in whose proposals are live chips the user can send (one running the user's ask)
    live_chips: bool = False
    # The draft note this turn writes (usr.ai_draft_notes): only it may set the room's plan or pick
    draft_note_id: Optional[int] = None
    # When the user's own turn started (its claim saved it as `pending`): while it runs, what it has
    # shown so far is saved on its conversation, for a page that lost the stream. None for a
    # check-in's or a draft note's turn, which nobody watches stream
    pending_since: Optional[datetime] = None
    # The lookups the server makes for it before its first step (tool, input), as if it had asked: a check-in
    # always starts from its board
    opening: tuple[tuple[str, dict[str, Any]], ...] = ()
    # What came of those it has made already (by tool), handed over rather than made again
    opened: dict[str, ToolOutcome] = field(default_factory=dict)
    # Whether the model has been called: until then nothing in the turn can have decided or done anything
    asked: bool = False
    limits: Limits = field(default_factory=Limits.chat)
    run: _Run = field(default_factory=_Run)
    messages: list[dict[str, Any]] = field(default_factory=list)
    results: dict[str, Any] = field(default_factory=dict)
    parts: list[dict[str, Any]] = field(default_factory=list)
    # The proposals (usr.ai_proposals ids) this turn made, to be tied to its row
    proposals: list[int] = field(default_factory=list)
    cost: int = 0
    context_tokens: int = 0
    tables: int = 0
    charts: int = 0
    chips: int = 0
    places: int = 0
    decisions: int = 0
    asks: int = 0
    # Times the model ended its turn with nothing said and nothing shown
    empty_replies: int = 0
    # What each tool handed back, in characters (most of what a turn costs is what it reads), and the
    # tools whose calls failed: for the turn's log line
    tool_chars: dict[str, int] = field(default_factory=dict)
    failed_tools: list[str] = field(default_factory=list)

    def answered(self) -> bool:
        """Whether the turn has anything to show: prose, or a block a tool made."""
        return bool(self.answer_text().strip() or self.tables or self.charts or self.chips or self.places
                    or self.decisions or self.asks)

    def feature(self) -> str:
        """What the turn is for, in the spend report's words (schemas/ai_spend.py)."""
        if self.checkin_id is not None:
            return "checkin"
        # The user's own turn in a check-in's or a draft note's conversation keeps that conversation's tools
        if self.tools is CHECKIN_TOOLS:
            return "checkin_reply"
        return "draft" if self.tools is DRAFT_TOOLS else "chat"

    def all_results(self) -> dict[str, Any]:
        return {**self.history.results, **self.results}

    def next_result_id(self) -> str:
        return f"r{len(self.history.results) + len(self.results) + 1}"

    def add_text(self, delta: str) -> None:
        if self.parts and self.parts[-1]["kind"] == "text":
            self.parts[-1]["text"] += delta
        else:
            self.parts.append({"kind": "text", "text": delta})

    def answer_text(self) -> str:
        return "".join(p["text"] for p in self.parts if p["kind"] == "text")


_EVENT = {data: event for event, data in AI_TURN_EVENTS.items() if isinstance(data, type)}


class Emitter:
    """Events for the stream. Never blocks the turn: an unbounded queue, and
    nothing is lost if no one is listening any more. It keeps what the stream's
    reader would be showing now (`status`, as the AI desk reads it: a status
    event sets it and the answer's text clears it) and how many events went out,
    for the turn's saved progress."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Optional[tuple[str, dict[str, Any]]]] = asyncio.Queue()
        self.status: Optional[str] = "Thinking"
        self.sent = 0

    def __call__(self, said: Union[AiTurnStatus, AiTurnText, AiTurnError, AiTurnDone, dict[str, Any]]) -> None:
        """A dict is a block, as the turn's parts keep it."""
        if isinstance(said, AiTurnStatus):
            self.status = said.text
        elif isinstance(said, AiTurnText):
            self.status = None
        self.sent += 1
        self.queue.put_nowait(("block", said) if isinstance(said, dict) else (_EVENT[type(said)], said.model_dump()))

    def close(self) -> None:
        self.queue.put_nowait(None)


# ---- the header each user message carries ----

# How the header names a points league's scoring (`tools.points_scoring`): ESPN's
# default is Court Vision's fpts, so the agent can quote fpts there as the league's own
_POINTS_SCORING = {"espn_default": "ESPN default points", "custom": "its own point values"}


def _team_facts(teams: list[dict[str, Any]], pinned: Optional[int]) -> str:
    if not teams:
        return "The user has no teams yet."

    def scoring(t: dict[str, Any]) -> str:
        named = _POINTS_SCORING.get(t.get("points_scoring") or "")
        return f"{t['scoring'] or 'unknown'} scoring" + (f": {named}" if named else "")
    facts = [f"team_id {t['team_id']} ({t['provider']}, {scoring(t)}, {t['season']})" for t in teams]
    line = "The user's teams: " + "; ".join(facts) + "."
    if pinned is not None and any(t["team_id"] == pinned for t in teams):
        line += f" Pinned team: team_id {pinned}."
    # The roster lock: who is never a drop, said before Dime plans a move rather than after a refusal
    kept = [f"team_id {t['team_id']}: " + ", ".join(
        p["name"] + (f" (player_id {p['player_id']})" if p.get("player_id") is not None else "")
        for p in t["protected"]) for t in teams if t.get("protected")]
    if kept:
        line += " Protected by the user, so never a drop: " + "; ".join(kept) + "."
    return line


async def header(user_id: int, pinned: Optional[int], now: Optional[datetime] = None, *,
                 conversation_id: Optional[int] = None) -> str:
    """Today, the season, and the user's teams, by ID and format only: names are
    league data, and the model can read them with get_my_teams. Then the digest of
    the agent's notes (its plans and the notes due for a recheck; services/dime/memory.py).
    In a conversation, what became of its earlier proposals (sent, dismissed, expired)
    comes last."""
    clock = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    today = nba_date_et() if now is None else clock.date()
    try:
        teams = await list_my_teams(user_id)
    except Exception:
        get_logger().warning("ai_turn_header_teams_failed", user_id=user_id)
        teams = []
    season = await _season_line()
    notes = ""
    try:
        notes = await memory.digest(user_id, today)
    except Exception:
        get_logger().warning("ai_turn_header_memory_failed", user_id=user_id)
    chips = ""
    if conversation_id is not None:
        try:
            chips = await proposals.header_line(conversation_id, user_id, now)
        except Exception:
            get_logger().warning("ai_turn_header_proposals_failed", conversation_id=conversation_id)
    # The clock too, so "in an hour" or "at 6:30 tonight" can be placed (schedule_ask)
    time_of_day = clock.strftime("%I:%M %p").lstrip("0")
    line = (f"Today is {today.strftime('%A')} {today.isoformat()} (US Eastern), {time_of_day} now. {season} "
            f"{_team_facts(teams, pinned)}")
    return "[" + " ".join(part for part in (line, notes, chips) if part) + "]"


def place_line(place: str) -> str:
    """Where the user asked from, as the client says it (the terminal pane on a desk, its team, day and
    view), on one line under the header: what "this page" and "here" mean. The client's words, like the
    message: whitespace folded so it stays one line."""
    return (f"[Asked from {' '.join(place.split())}. \"This page\", \"here\" and \"on screen\" mean that "
            "place: read what it shows with the tools.]")


# ---- one model call, streamed ----

async def _stream_call(turn: Turn, emit: Emitter, *, final: bool, messages: list[dict[str, Any]]) -> Any:
    notes: dict[int, str] = {}
    try:
        with timed("claude", "POST claude messages (stream)"):
            async with get_client().beta.messages.stream(
                model=settings.ai_agent_model,
                max_tokens=MAX_TOKENS,
                # The fixed prefix (tools + system) gets its own breakpoint, shared by
                # every conversation; the top-level one caches each conversation so far.
                system=[{"type": "text", "text": AGENT_PROMPT, "cache_control": {"type": "ephemeral"}}],
                tools=turn.tools,
                messages=messages,
                thinking=THINKING,
                output_config={"effort": settings.ai_agent_effort},
                cache_control={"type": "ephemeral"},
                betas=[FALLBACK_BETA, UPDATES_BETA, BINDING_BETA],
                fallbacks="default",
                **({"tool_choice": {"type": "none"}} if final else {}),
            ) as stream:
                async for event in stream:
                    if event.type == "content_block_start" and event.content_block.type == "text":
                        # A new text block (the answer after a lookup) starts a new paragraph
                        if turn.answer_text() and not turn.answer_text().endswith("\n"):
                            turn.add_text("\n\n")
                            emit(AiTurnText(delta="\n\n"))
                    elif event.type == "content_block_delta":
                        delta = event.delta
                        if delta.type == "text_delta" and delta.text:
                            turn.add_text(delta.text)
                            emit(AiTurnText(delta=delta.text))
                        elif delta.type == "thinking_delta" and delta.thinking:
                            notes[event.index] = notes.get(event.index, "") + delta.thinking
                    elif event.type == "content_block_stop" and notes.get(event.index, "").strip():
                        emit(AiTurnStatus(text=notes.pop(event.index).strip(), kind="note"))
                return await stream.get_final_message()
    except anthropic.AnthropicError as exc:
        raise map_sdk_error(exc) from exc


# ---- tools ----

async def _run_one(turn: Turn, block: Any, emit: Emitter) -> dict[str, Any]:
    name, raw = block.name, block.input
    emit(AiTurnStatus(text=STATUS.get(name, "Working"), kind="tool", tool=name))
    if name in DISPLAY_TOOL_NAMES:
        try:
            if name == SHOW_CHART["name"]:
                shown = show_chart(raw, turn.all_results(), f"c{turn.charts + 1}")
                turn.charts += 1
            elif name == SHOW_PLACE["name"]:
                shown = show_place(raw, turn.all_results(), f"pl{turn.places + 1}", build=turn.build)
                turn.places += 1
            else:
                shown = show_table(raw, turn.all_results(), f"t{turn.tables + 1}")
                turn.tables += 1
        except DisplayError as exc:
            return {"type": "tool_result", "tool_use_id": block.id, "content": str(exc), "is_error": True}
        turn.parts.append({"kind": "block", "block": shown.block})
        emit(shown.block)
        return {"type": "tool_result", "tool_use_id": block.id, "content": shown.summary}

    outcome = turn.opened.pop(name, None)
    if outcome is None:
        outcome = await run_tool(name, raw, ctx=ToolContext(user_id=turn.user_id, conversation_id=turn.conversation_id,
                                                            build=turn.build, checkin_id=turn.checkin_id,
                                                            checkin_run=turn.checkin_run,
                                                            draft_note_id=turn.draft_note_id,
                                                            live_chips=turn.live_chips),
                                 allowed=turn.allowed)
    if outcome.is_error:
        return {"type": "tool_result", "tool_use_id": block.id, "content": outcome.content, "is_error": True}
    result_id = turn.next_result_id()
    data = json.loads(outcome.content)
    chip = data.pop(CHIP_KEY, None)
    if chip is not None:
        # A proposal: the chip (ESPN ids and all) is the user's block, never the model's result
        turn.chips += 1
        shown = {"type": "proposal", "id": f"p{turn.chips}", **chip}
        turn.parts.append({"kind": "block", "block": shown})
        turn.proposals.append(chip["proposal_id"])
        emit(shown)
    decision = data.pop(DECISION_KEY, None)
    if decision is not None:
        # A check-in's call: shown in its conversation for the user to agree or disagree with
        turn.decisions += 1
        shown = {"type": "decision", "id": f"d{turn.decisions}", **decision}
        turn.parts.append({"kind": "block", "block": shown})
        emit(shown)
    ask = data.pop(ASK_KEY, None)
    if ask is not None:
        # An ask saved (or cancelled): shown in the chat with its time and a Cancel
        turn.asks += 1
        shown = {"type": "ask", "id": f"a{turn.asks}", **conversations.storable(ask)}
        turn.parts.append({"kind": "block", "block": shown})
        emit(shown)
    # What the model reads speaks Eastern, as the prompt says (the chip and the call above keep
    # the server's own instants: they are the user's blocks)
    data = in_eastern(data)
    turn.results[result_id] = {"tool": name, "input": raw if isinstance(raw, dict) else {}, "data": data}
    turn.run.names |= _names_in(outcome.content)
    return {"type": "tool_result", "tool_use_id": block.id,
            # No spaces between the values: in a long table they would be a tenth of it
            "content": json.dumps({"result_id": result_id, **data}, default=str, ensure_ascii=False,
                                  separators=(",", ":"))}


async def _run_tools(turn: Turn, tool_uses: list[Any], emit: Emitter) -> list[dict[str, Any]]:
    """Every tool_use gets a tool_result, all in one user message. Lookups run
    together; display calls run after them, in the order the model made them. A
    call past its limit is refused, not run: lookups have one, the answer tools another."""
    used = {True: 0, False: 0}
    for call in turn.run.tool_calls:
        used[call.name in ANSWER_TOOL_NAMES] += 1
    runnable, over = [], []
    for block in tool_uses:
        answers = block.name in ANSWER_TOOL_NAMES
        (runnable if used[answers] < turn.limits.tool_calls else over).append(block)
        used[answers] += 1
    lookups = [b for b in runnable if b.name not in DISPLAY_TOOL_NAMES]
    displays = [b for b in runnable if b.name in DISPLAY_TOOL_NAMES]
    by_id: dict[str, dict[str, Any]] = {}
    for block, result in zip(lookups, await asyncio.gather(*(_run_one(turn, b, emit) for b in lookups))):
        by_id[block.id] = result
    for block in displays:
        by_id[block.id] = await _run_one(turn, block, emit)
    for block in over:
        spent = ANSWERS_SPENT if block.name in ANSWER_TOOL_NAMES else BUDGET_SPENT
        by_id[block.id] = {"type": "tool_result", "tool_use_id": block.id, "content": spent, "is_error": True}
    for block in tool_uses:
        result = by_id[block.id]
        turn.tool_chars[block.name] = turn.tool_chars.get(block.name, 0) + len(result.get("content") or "")
        if result.get("is_error"):
            turn.failed_tools.append(block.name)
        raw = block.input if isinstance(block.input, dict) else {}
        turn.run.tool_calls.append(AiToolCall(name=block.name, input=raw, is_error=bool(by_id[block.id].get("is_error"))))
    return [by_id[block.id] for block in tool_uses]


# ---- the made-up-number check ----

_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{4}-\d{2}\b")


def _numbers(text: str) -> list[str]:
    return _NUMBER.findall(text)


def _source_numbers(value: Any, out: set[float]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        out.add(float(value))
    elif isinstance(value, str):
        out.update(float(n) for n in _numbers(value))
    elif isinstance(value, dict):
        for item in value.values():
            _source_numbers(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _source_numbers(item, out)


# A clock time: "7:30 PM", "7 pm", "7:30:00 p.m.", or a bare "19:30" / "7:30", also inside
# a timestamp ("2026-11-17T14:30:00-05:00", whose offset is not a clock)
_CLOCK = re.compile(r"(?<![\w.:])(\d{1,2})(?::([0-5]\d)(?::[0-5]\d)?)?\s?([AaPp])\.?[Mm]\b\.?"
                    r"|(?:(?<=\dT)|(?<![\w.:+-]))(\d{1,2}):([0-5]\d)(?::[0-5]\d(?:\.\d+)?)?(?!\d|[:.]\d)")


def _clock_minutes(match: re.Match[str]) -> set[int]:
    """The times of day (minutes after midnight) a clock can mean: one with AM/PM is
    one time, a bare one that could be on either half of the day ("7:30", "12:30") is two."""
    h12, m12, half, h, m = match.groups()
    if half is not None:
        hour = int(h12)
        if not 1 <= hour <= 12:
            return set()
        return {((hour % 12) + (12 if half.lower() == "p" else 0)) * 60 + int(m12 or 0)}
    hour, minute = int(h), int(m)
    if hour > 23:
        return set()
    if 1 <= hour <= 12:
        return {(hour % 12) * 60 + minute, ((hour % 12) + 12) * 60 + minute}
    return {hour * 60 + minute}


def _source_clocks(value: Any, out: set[int]) -> None:
    if isinstance(value, str):
        for match in _CLOCK.finditer(value):
            out |= _clock_minutes(match)
    elif isinstance(value, dict):
        for item in value.values():
            _source_clocks(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _source_clocks(item, out)


def ungrounded_numbers(text: str, sources: list[Any], names: set[str] = frozenset()) -> int:
    """Numbers in the answer that no source supports. A number is supported when
    a source number rounds to it at the precision it was written with, or does
    as a percentage (0.523 -> 52.3%). Dates and names ("76ers") are removed
    first, and so is a clock time a source carries in any form (a tip the tool
    gave as "19:30", written "7:30 PM ET" as the prompt asks). Logged, not
    blocked; the eval is where it fails."""
    for name in sorted((n for n in names if n), key=len, reverse=True):
        text = re.sub(rf"(?<!\d){re.escape(name)}(?!\d)", " ", text, flags=re.IGNORECASE)
    text = _DATE.sub(" ", text)
    clocks: set[int] = set()
    for source in sources:
        _source_clocks(source, clocks)
    if clocks:
        text = _CLOCK.sub(lambda match: " " if _clock_minutes(match) & clocks else match.group(), text)
    known: set[float] = set()
    for source in sources:
        _source_numbers(source, known)
    known |= {k * 100 for k in known if -1 <= k <= 1}

    def supported(written: str) -> bool:
        places = len(written.split(".")[1]) if "." in written else 0
        value = float(written)
        return any(round(k, places) == value for k in known)

    return sum(1 for n in _numbers(text) if not supported(n))


# ---- the made-up-place check ----

FIND_IN_APP = "find_in_app"
# Results whose numbers never ground an answer's: the app map's sample data, notes, and the
# check-in's own logged calls (their summary and reason are the model's words)
NOT_SOURCES = frozenset({FIND_IN_APP, *memory.MEMORY_TOOL_NAMES, LOG_DECISION_NAME})


def _source(result: dict[str, Any]) -> Any:
    """What a tool result supports a number with: on a check-in's board, not the agent's own notes and calls."""
    if result["tool"] != CHECKIN_BOARD_NAME:
        return result["data"]
    return {k: v for k, v in result["data"].items() if k not in checkin_board.WORDS}


# What an answer names in the app: a bold or quoted span of a few words
_NAMED = re.compile(r"\*\*([^*\n]{1,60})\*\*|\"([^\"\n]{1,60})\"|“([^”\n]{1,60})”")
_MAX_NAME_WORDS = 6
# A span is a place when the answer sends the user to it: a verb of getting
# somewhere just before it ("open **Market**", "tap \"Send\"") or a word for a
# part of the app just after it ("the **Market** view"), or a step in a trail
# ("Week › **Market**"). Bold for emphasis ("**Hold** him", "**Add Kessler**")
# is none of these.
_GO = frozenset(
    "click clicking tap tapping press pressing hit open opening select choose toggle switch flip "
    "go head navigate visit find use under".split()
)
_PART = frozenset(
    "tab tabs button buttons desk desks menu view views panel pane page screen sheet dialog link toggle "
    "switch key shortcut option options setting settings section tray slider field box column lens "
    "mode list rail".split()
)
_BEFORE, _AFTER = 4, 3
_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)?")
_SENTENCE_END = re.compile(r"[.!?:;]\s|\n")


def _text_of(value: Any) -> str:
    return (value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)).casefold()


def _sends_there(text: str, start: int, end: int) -> bool:
    """Whether the span at text[start:end] is somewhere the answer sends the user."""
    before = text[:start]
    cut = max((m.end() for m in _SENTENCE_END.finditer(before)), default=0)
    before = before[cut:]
    after = text[end:]
    stop = _SENTENCE_END.search(after)
    after = after[:stop.start()] if stop else after
    if before.rstrip().endswith(("›", ">")) or after.lstrip().startswith(("›", ">")):
        return True
    words_before = [w.casefold() for w in _WORD.findall(before)][-_BEFORE:]
    words_after = [w.casefold() for w in _WORD.findall(after)][:_AFTER]
    return any(w in _GO for w in words_before) or any(w in _PART for w in words_after)


def placed_names(text: str) -> list[str]:
    """The bold or quoted names an answer sends the user to, as written."""
    out = []
    for match in _NAMED.finditer(text):
        group = next(i for i, g in enumerate(match.groups(), start=1) if g is not None)
        name = match.group(group).strip().strip(".,:;!?")
        if not name or len(name.split()) > _MAX_NAME_WORDS or not re.search(r"[^\W\d_]", name):
            continue
        if _sends_there(text, match.start(), match.end()):
            out.append(name)
    return out


def made_up_places(text: str, app: list[Any], others: list[Any]) -> list[str]:
    """The places an answer names (`placed_names`) that appear in no find_in_app
    result of the conversation (docs/APP_MAP_PLAN.md § 5): a button or screen the
    model made up. A name the other lookups or the user's own words contain (a
    player's, a category) is data, not a place."""
    known = [_text_of(v) for v in [*app, *others]]
    return [name for name in placed_names(text) if not any(name.casefold() in k for k in known)]


def ungrounded_places(text: str, app: list[Any], others: list[Any]) -> int:
    """How many places the answer made up. Logged, not blocked; the eval is where it fails."""
    return len(made_up_places(text, app, others))


# ---- the turn ----

# How often a running turn's progress is saved on its conversation, while anything changed
PROGRESS_SECONDS = 1.0


def _progress(turn: Turn, emit: Emitter) -> dict[str, Any]:
    """The turn as shown so far, copied on the loop: the text part still being written
    is a fresh dict, so the write in the DB executor reads a list nothing changes."""
    return conversations.pending_turn(turn.message, turn.pending_since, status=emit.status,
                                      parts=[dict(p) for p in turn.parts])


async def _keep_progress(turn: Turn, emit: Emitter) -> None:
    """Save what the turn has shown, every PROGRESS_SECONDS while anything changed,
    until it is cancelled. A failed write is logged and tried again on the next tick."""
    saved = 0
    while True:
        await asyncio.sleep(PROGRESS_SECONDS)  # noqa: TID251 between two saves of a turn that is running, and it ends with the turn
        if emit.sent == saved:
            continue
        sent = emit.sent
        try:
            await conversations.save_progress(turn.conversation_id, _progress(turn, emit))
        except Exception:
            get_logger().warning("ai_turn_progress_failed", conversation_id=turn.conversation_id)
            continue
        saved = sent


async def _step(turn: Turn, emit: Emitter, *, final: bool) -> list[Any]:
    """One model call: made, paid for, checked, and added to the turn's messages. Returns the
    tool calls to run, none when the model is done."""
    response = await _stream_call(turn, emit, final=final, messages=[*turn.history.messages, *turn.messages])
    turn.run.record(response)
    turn.cost = spend.cost_micros(
        turn.run.model or settings.ai_agent_model,
        input_tokens=turn.run.input_tokens, output_tokens=turn.run.output_tokens,
        cache_read_input_tokens=turn.run.cache_read_input_tokens,
        cache_creation_input_tokens=turn.run.cache_creation_input_tokens)
    usage = response.usage
    turn.context_tokens = ((usage.input_tokens or 0) + (usage.cache_read_input_tokens or 0)
                           + (usage.cache_creation_input_tokens or 0))

    if response.stop_reason == "refusal":
        raise AppError("AI_DECLINED", "The assistant can't help with that", status_code=422, log_level="warning")
    if response.stop_reason == "max_tokens":
        raise ProviderError("anthropic", "The answer was cut off; try a narrower question",
                            error_code="AI_INCOMPLETE")

    content = _served_content(response.content)
    turn.messages.append({"role": "assistant", "content": [block.to_dict() for block in content]})
    if response.stop_reason != "tool_use":
        return []
    return [block for block in content if block.type == "tool_use"]


async def _open(turn: Turn, emit: Emitter) -> None:
    """Make the turn's opening lookups and hand them over as the model's own first step: a tool result is
    data to it, never the user's words, whoever wrote the names and headlines in it."""
    blocks = [ToolUseBlock(type="tool_use", id=f"toolu_{uuid.uuid4().hex}", name=name, input=raw)
              for name, raw in turn.opening]
    turn.messages.append({"role": "assistant", "content": [
        {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input} for b in blocks]})
    turn.messages.append({"role": "user", "content": await _run_tools(turn, blocks, emit)})


async def run_turn(turn: Turn, emit: Emitter, *, header_line: str) -> TurnResult:
    """Run one turn to the end, write it, and close the stream. Never raises:
    failures become an `error` event and the turn's outcome, which it returns."""
    started = time.monotonic()
    progress = asyncio.create_task(_keep_progress(turn, emit)) if turn.pending_since is not None else None  # noqa: TID251 ends with the turn
    outcome = "INTERNAL_ERROR"
    cut_off = False
    turn_id: Optional[int] = None
    ungrounded: Optional[int] = None
    places: Optional[int] = None
    made_up: list[str] = []
    user_content = f"{header_line}\n\n{turn.message}"
    turn.messages.append({"role": "user", "content": user_content})
    try:
        limits = turn.limits
        async with asyncio.timeout(limits.timeout_seconds):
            max_cost = round(limits.max_usd * 1_000_000)
            if turn.opening:
                await _open(turn, emit)
            for call in range(1, limits.model_calls + 1):
                if call > 1:
                    # A new step: whatever the last status said (a table, a lookup) is done
                    emit(AiTurnStatus(text="Thinking", kind="step"))
                final = call == limits.model_calls or turn.cost >= max_cost
                turn.asked = True
                tool_uses = await _step(turn, emit, final=final)
                if final or not tool_uses:
                    break
                turn.messages.append({"role": "user", "content": await _run_tools(turn, tool_uses, emit)})
            if not turn.answered():
                turn.empty_replies += 1
                results = turn.messages[-2]["content"]
                if isinstance(results, list) and turn.cost < max_cost:
                    # It read what it asked for and then said nothing: ask for the answer once, in place of
                    # the empty reply, rather than throw the reading away
                    turn.messages.pop()
                    results.append({"type": "text", "text": ANSWER_NOW})
                    emit(AiTurnStatus(text="Thinking", kind="step"))
                    await _step(turn, emit, final=True)
                    turn.empty_replies += not turn.answered()
        if not turn.answered():
            raise ProviderError("anthropic", "The assistant returned no answer; try again", error_code="AI_INCOMPLETE")
        # The header's note digest is not a source either (memory.without_note_texts)
        user_texts = [memory.without_note_texts(text) for text in
                      (user_content, *(m["content"] for m in turn.history.messages
                                       if m["role"] == "user" and isinstance(m["content"], str)))]
        app = [r["data"] for r in turn.all_results().values() if r["tool"] == FIND_IN_APP]
        ungrounded = ungrounded_numbers(
            turn.answer_text(),
            # A number in a crawled screen is sample data, and one in a note is the
            # agent's own earlier words: neither is a source for the user's stats
            [_source(r) for r in turn.all_results().values() if r["tool"] not in NOT_SOURCES]
            + [r["input"] for r in turn.results.values() if r["tool"] not in NOT_SOURCES]
            + user_texts,
            turn.run.names,
        )
        made_up = made_up_places(turn.answer_text(), app,
                                 [r["data"] for r in turn.all_results().values() if r["tool"] != FIND_IN_APP]
                                 + user_texts)
        places = len(made_up)
        outcome = "ok"
    except TimeoutError:
        outcome = "AI_TIMEOUT"
        emit(AiTurnError(code=outcome, message="The assistant took too long; try again"))
    except AppError as exc:
        outcome = exc.error_code
        emit(AiTurnError(code=outcome, message=exc.message))
    except asyncio.CancelledError:
        cut_off = True          # from outside (we are stopping), which says nothing about the turn
        raise
    except Exception:
        get_logger().exception("ai_turn_failed", conversation_id=turn.conversation_id)
        emit(AiTurnError(code=outcome, message="Something went wrong; try again"))
    finally:
        duration_ms = round((time.monotonic() - started) * 1000)
        if progress is not None:
            # A save still in the DB executor can land after the row: it finds the claim gone and changes nothing
            progress.cancel()
            await asyncio.gather(progress, return_exceptions=True)
        try:
            turn_id = await conversations.record(
                turn.conversation_id,
                {
                    "user_id": turn.user_id,
                    "message": turn.message,
                    # Only a finished turn becomes history: a half-done one would
                    # end on an unanswered tool call, or on a refused answer
                    "messages": turn.messages if outcome == "ok" else None,
                    "results": turn.results if outcome == "ok" else {},
                    "parts": turn.parts,
                    "tool_calls": [c.model_dump() for c in turn.run.tool_calls],
                    "outcome": outcome,
                    "model": turn.run.model or None,
                    "model_calls": turn.run.model_calls,
                    "input_tokens": turn.run.input_tokens,
                    "output_tokens": turn.run.output_tokens,
                    "cache_read_input_tokens": turn.run.cache_read_input_tokens,
                    "cache_creation_input_tokens": turn.run.cache_creation_input_tokens,
                    "context_tokens": turn.context_tokens,
                    "cost_micros": turn.cost,
                    "duration_ms": duration_ms,
                    "ungrounded_numbers": ungrounded,
                },
                title=conversations.title_of(turn.message),
                reservation_id=turn.reservation_id,
                proposal_ids=turn.proposals,
            )
        except Exception:
            # The spend is real even when the row isn't: settle it on its own (or,
            # failing that, it stays charged at the ceiling), and release the
            # conversation so the user can go on
            get_logger().exception("ai_turn_record_failed", conversation_id=turn.conversation_id, cost_micros=turn.cost)
            await _settle_quietly(turn)
            await _release_quietly(turn.conversation_id)
        _log_turn(turn, outcome, duration_ms, ungrounded, turn_id, places, made_up=made_up)
        if not cut_off:
            record_call(turn.feature(), turn.run, outcome, ms=duration_ms, cost_micros=turn.cost, turn=turn_id)
        try:
            month = await spend.month_spend(turn.user_id)
            spent = AiTurnSpend(month_usd=month.user / 1e6, cap_usd=month.user_cap / 1e6)
        except Exception:
            spent = None
        emit(AiTurnDone(turn_id=turn_id, outcome=outcome, cost_usd=turn.cost / 1e6,
                        model_calls=turn.run.model_calls, duration_ms=duration_ms, spend=spent))
        emit.close()
    return TurnResult(turn_id=turn_id, outcome=outcome, cost=turn.cost)


async def _settle_quietly(turn: Turn) -> None:
    if turn.reservation_id is None:
        return
    try:
        await spend.settle(turn.reservation_id, turn.cost)
    except Exception:
        get_logger().exception("ai_spend_settle_failed", reservation_id=turn.reservation_id, cost_micros=turn.cost)


async def _release_quietly(conversation_id: int) -> None:
    try:
        await conversations.release(conversation_id)
    except Exception:
        get_logger().exception("ai_conversation_release_failed", conversation_id=conversation_id)


# The made-up places a turn's log line names, so a count can be read without the answer
_LOGGED_PLACES = 5


def _log_turn(turn: Turn, outcome: str, duration_ms: int, ungrounded: Optional[int], turn_id: Optional[int],
              places: Optional[int] = None, *, made_up: Optional[list[str]] = None) -> None:
    run = turn.run
    get_logger().info(
        "ai_turn",
        conversation_id=turn.conversation_id,
        turn_id=turn_id,
        user_id=turn.user_id,
        outcome=outcome,
        model=run.model or settings.ai_agent_model,
        effort=settings.ai_agent_effort,
        model_calls=run.model_calls,
        tool_calls=[call.name for call in run.tool_calls],
        tool_errors=sum(call.is_error for call in run.tool_calls),
        failed_tools=turn.failed_tools,
        tool_chars=turn.tool_chars,
        tables=turn.tables,
        charts=turn.charts,
        places=turn.places,
        decisions=turn.decisions,
        checkin_id=turn.checkin_id,
        input_tokens=run.input_tokens,
        output_tokens=run.output_tokens,
        cache_read_input_tokens=run.cache_read_input_tokens,
        cache_creation_input_tokens=run.cache_creation_input_tokens,
        context_tokens=turn.context_tokens,
        cost_micros=turn.cost,
        fallback=run.fallback,
        declined_attempts_billed=run.declined_attempts_billed,
        stop_reason=run.stop_reason,
        empty_replies=turn.empty_replies,
        duration_ms=duration_ms,
        ungrounded_numbers=ungrounded,
        ungrounded_places=places,
        made_up_places=(made_up or [])[:_LOGGED_PLACES],
        prior_turns=turn.history.turns,
        request_ids=run.request_ids,
    )


# Turns still running after their stream closed; held so they aren't collected
_RUNNING: set[asyncio.Task] = set()


def start(turn: Turn, header_line: str) -> Emitter:
    """Run the turn in its own task and return the stream of its events."""
    emit = Emitter()
    task = asyncio.create_task(run_turn(turn, emit, header_line=header_line))  # noqa: TID251 a turn goes on when its reader leaves. A deploy cuts it
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return emit
