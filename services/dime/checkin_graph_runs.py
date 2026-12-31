"""
The decision graph run beside Dime's check-ins, and kept (usr.ai_checkin_graphs, migration 0087).

When a check-in ends, the graph (services/dime/checkin_graph.py) works out the same calls from the board
the check-in opened with, which its turn stored, and the row says how the two compare. That is the whole
effect: nothing reads the row to act, and a graph that fails costs the check-in nothing.

A run takes every check-in of the team's last `BACK` days that has no row under the current rules, not
just the one that ended. So one cut short by a restart, or by Jev being down, is made up by the next
check-in, and raising the rules' `VERSION` works the past days out again.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from peewee import JOIN, fn

from core.settings import settings
from cv_core.jev import Decision, JevClient
from cv_core.logging import get_logger
from db.base import db_operation
from db.models.ai_conversations import AiProposal, AiTurn
from db.models.autopilot import AiCheckin, AiCheckinGraph, AiDecision
from services.dime import checkin_board, checkin_graph
from services.dime.checkin_graph import ASKED, DIFFERS, SAME, Board, Fork

log = get_logger("ai.checkin_graph")

BACK = timedelta(days=14)
# Check-ins worked out in one go: more than a day's, so a new version catches up in a day or two
AT_ONCE = 20


def client() -> JevClient:
    key = settings.openrouter_api_key
    return JevClient(key.get_secret_value() if key is not None else None, settings.checkin_graph_model)


# ------------------------------- DB ------------------------------- #


@dataclass(frozen=True)
class Stored:
    """A check-in as the graph needs it: the board it opened with, and its calls with their proposals."""

    checkin_id: int
    kind: str
    at: datetime
    board: Mapping[str, Any]
    named: list[int]                     # the players its events were about
    calls: list[tuple[Any, Any]]


@db_operation("ai.checkin_graph_waiting")
def _waiting(team_id: int, since: datetime, version: int, limit: int) -> list[Stored]:
    """The team's finished check-ins that opened with a board and have no graph under `version`, newest first.
    One that was cut off and run again isn't taken: its calls were made from two boards, and only the second is kept."""
    from services.dime.checkins import ASK, DONE
    opening = AiTurn.results["r1"]           # a turn's first lookup: the server's own, before the model's
    graph = (AiCheckinGraph.checkin_id == AiCheckin.id) & (AiCheckinGraph.version == version)
    rows = (AiCheckin.select(AiCheckin, AiTurn.results.alias("results"))
            .join(AiTurn, on=(AiCheckin.turn_id == AiTurn.id))
            .switch(AiCheckin).join(AiCheckinGraph, JOIN.LEFT_OUTER, on=graph)
            .where(AiCheckin.team_id == team_id, AiCheckin.state == DONE, AiCheckin.kind != ASK,
                   AiCheckin.started_at >= since, opening["tool"] == checkin_board.NAME,
                   AiCheckinGraph.checkin_id.is_null(), fn.COALESCE(AiCheckin.runs, 1) <= 1)
            .order_by(AiCheckin.id.desc()).limit(limit).objects())
    out = []
    for row in rows:
        opened = row.results["r1"]
        calls = list(AiDecision.select(AiDecision, AiProposal)
                     .join(AiProposal, JOIN.LEFT_OUTER, on=(AiDecision.proposal_id == AiProposal.id), attr="chip")
                     .where(AiDecision.checkin_id == row.id).order_by(AiDecision.id))
        out.append(Stored(row.id, row.kind, row.started_at, opened["data"], opened["input"].get("players") or [],
                          [(d, getattr(d, "chip", None) if d.proposal_id_id is not None else None) for d in calls]))
    return out


@db_operation("ai.checkin_graph_keep")
def _keep(**fields: Any) -> bool:
    """Store a graph; False when another run stored this check-in's first."""
    return AiCheckinGraph.insert(**fields).on_conflict_ignore().execute() is not None


# ------------------------------- a run ------------------------------- #


async def _decide(jev: JevClient, board: Board, forks: list[Fork]) -> Optional[Decision]:
    """Jev's answers to the forks that wait on it; None when none does."""
    state, questions = checkin_graph.request_of(board, forks)
    return await asyncio.to_thread(jev.decide, state, questions) if questions else None


def _cost(decision: Optional[Decision]) -> Optional[int]:
    """What Jev's request cost, in micros: nothing when none was made, None when its answer didn't say."""
    if decision is None:
        return 0
    return None if decision.cost_usd is None else round(decision.cost_usd * 1_000_000)


async def _run(jev: JevClient, stored: Stored) -> Optional[bool]:
    """One check-in's graph, worked out and kept: whether its row is new, or None when Jev couldn't be
    asked, for a later run."""
    board = Board(stored.board, stored.at, stored.named)
    forks = checkin_graph.forks(board)
    decision = await _decide(jev, board, forks)
    if decision is not None and not decision.ok:
        return None                      # the client has logged why
    checkin_graph.settle(forks, decision.answers if decision is not None else {})
    calls = checkin_graph.calls_of(stored.calls, board.today)
    results, missed = checkin_graph.compare(forks, calls, board)
    counts = Counter(results.values())
    cost = _cost(decision)
    new = await _keep(checkin_id=stored.checkin_id, version=checkin_graph.VERSION, created_at=datetime.now(timezone.utc),
                      forks=[{**f.view(), "result": results.get(f.key)} for f in forks], calls=calls, missed=missed,
                      same=counts[SAME], differs=counts[DIFFERS], asked=counts[ASKED],
                      model=decision.model if decision is not None else None,
                      input_tokens=decision.input_tokens if decision is not None else 0, cost_micros=cost)
    if not new:
        return False                     # another check-in of the team ended meanwhile and worked it out too
    log.info("ai_checkin_graph", checkin_id=stored.checkin_id, kind=stored.kind, version=checkin_graph.VERSION,
             same=counts[SAME], differs=counts[DIFFERS], asked=counts[ASKED], missed=missed, cost_micros=cost,
             forks=[" ".join(str(w) for w in (f.key, f.by, f.pick, f.chance, results.get(f.key)) if w is not None)
                    for f in forks])
    return True


async def beside(team_id: int, now: datetime) -> int:
    """The graph for the check-in that just ended and any before it without one; how many were kept.
    Stops at the first Jev can't be asked about: whatever is wrong with it would meet the rest too."""
    jev = client()
    if not jev.enabled:
        return 0
    kept = 0
    for stored in await _waiting(team_id, now - BACK, checkin_graph.VERSION, AT_ONCE):
        new = await _run(jev, stored)
        if new is None:
            break
        kept += new
    return kept
