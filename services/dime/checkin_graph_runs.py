"""
The decision graph run on Dime's check-ins, and kept (usr.ai_checkin_graphs, migration 0087).

**Before** a check-in between Dime's mornings (`before`): whether its board holds anything new to decide
since Claude last looked. When it doesn't, the check-in is skipped, and its row here says what the graph
made of it. Whatever the graph can't tell (Jev is down, or Claude hasn't had its morning yet) is a check-in
that runs. It never makes a move.

**Beside** one that ran (`beside`): when a check-in ends, the graph (services/dime/checkin_graph.py) works out
the same calls from the board the check-in opened with, which its turn stored, and the row says how the two
compare. Those rows are also what `before` knows Claude has looked at. A graph that fails costs the check-in
nothing.

A run beside takes every check-in of the team's last `BACK` days that has no row under the current rules, not
just the one that ended. So one cut short by a restart, or by Jev being down, is made up by the next
check-in, and raising the rules' `VERSION` works the past days out again.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Collection, Mapping, Optional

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
# Claude's morning counts until the next day's. Past this there was none that day, and every check-in runs until
# there is one
MORNING_HOLDS = timedelta(hours=30)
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


@db_operation("ai.checkin_graph_seen")
def _seen(team_id: int, since: datetime, version: int) -> Optional[set[str]]:
    """What the team's check-ins put in front of Claude from its last morning on; None when that one failed or was
    missed, or there was none since `since`: a day's questions can read like the day before's, so Claude has to
    have had this day's. One whose graph isn't kept yet adds nothing, so what it held counts as new."""
    from services.dime.checkins import ASK, DONE, MORNING, WEEKLY
    mornings = AiCheckin.kind.in_((MORNING, WEEKLY))
    graph = (AiCheckinGraph.checkin_id == AiCheckin.id) & (AiCheckinGraph.version == version)
    rows = list(AiCheckin.select(AiCheckin.kind, AiCheckin.state, AiCheckinGraph.forks)
                .join(AiCheckinGraph, JOIN.LEFT_OUTER, on=graph)
                .where(AiCheckin.team_id == team_id, AiCheckin.kind != ASK, (AiCheckin.state == DONE) | mornings,
                       AiCheckin.started_at >= since)
                .order_by(AiCheckin.started_at.desc(), AiCheckin.id.desc()).tuples())
    seen: set[str] = set()
    for kind, state, forks in rows:
        seen |= checkin_graph.looked_at(forks or ())
        if kind in (MORNING, WEEKLY):
            return seen if state == DONE else None
    return None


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


async def _picks(jev: JevClient, board: Board) -> Optional[tuple[list[Fork], Optional[Decision]]]:
    """The board's forks, each with its pick, and Jev's answer; None when Jev couldn't be asked."""
    forks = checkin_graph.forks(board)
    decision = await _decide(jev, board, forks)
    if decision is not None and not decision.ok:
        return None                      # the client has logged why
    checkin_graph.settle(forks, decision.answers if decision is not None else {})
    return forks, decision


def _of_jev(decision: Optional[Decision]) -> dict[str, Any]:
    return {"model": decision.model if decision is not None else None,
            "input_tokens": decision.input_tokens if decision is not None else 0, "cost_micros": _cost(decision)}


def _line(fork: Fork, result: Optional[str] = None) -> str:
    """A pick in the log: its key, who made it and how sure, how it compared, and the players it moves."""
    words = (fork.key, fork.by, fork.pick, fork.chance, result, *(f"{k}={v}" for k, v in fork.move.items()))
    return " ".join(str(w) for w in words if w is not None)


async def looked_at(team_id: int, now: datetime) -> Optional[set[str]]:
    """What Claude has had in front of it on the team since its last morning, for `before`. None when that can't
    make a check-in quiet: the graph is switched off, or Claude hasn't had the day's first look."""
    if not client().enabled:
        return None
    seen = await _seen(team_id, now - MORNING_HOLDS, checkin_graph.VERSION)
    if seen is None:
        log.info("ai_checkin_look", team_id=team_id, quiet=None, why="no_morning")
    return seen


async def before(checkin_id: int, board: Board, seen: Collection[str], news: Collection[int]) -> Optional[list[Fork]]:
    """What a check-in's board holds to decide that Claude hasn't looked at (`looked_at`), or not since there was
    news about its players (`news`: everyone in the events Claude hasn't heard of). Nothing (an empty list) means that the check-in can be skipped, and its graph is kept. None when it can't be said: a part of
    the board wasn't read (no news read isn't no news), or Jev can't be asked."""
    picked = None if board.unread else await _picks(client(), board)
    if picked is None:
        log.info("ai_checkin_look", checkin_id=checkin_id, quiet=None, why="unread" if board.unread else "jev",
                 unread=sorted(board.unread))
        return None
    forks, decision = picked
    new = checkin_graph.new_to_decide(forks, seen, news)
    if not new:
        await _keep(checkin_id=checkin_id, version=checkin_graph.VERSION, created_at=datetime.now(timezone.utc),
                    forks=[f.view() for f in forks], calls=[], missed=[], same=0, differs=0, asked=0, **_of_jev(decision))
    log.info("ai_checkin_look", checkin_id=checkin_id, quiet=not new, new=[_line(f) for f in new], forks=len(forks))
    return new


async def _run(jev: JevClient, stored: Stored) -> Optional[bool]:
    """One check-in's graph, worked out and kept: whether its row is new, or None when Jev couldn't be
    asked, for a later run."""
    board = Board(stored.board, stored.at, stored.named)
    picked = await _picks(jev, board)
    if picked is None:
        return None
    forks, decision = picked
    calls = checkin_graph.calls_of(stored.calls, board.today)
    results, missed = checkin_graph.compare(forks, calls, board)
    counts = Counter(results.values())
    new = await _keep(checkin_id=stored.checkin_id, version=checkin_graph.VERSION, created_at=datetime.now(timezone.utc),
                      forks=[{**f.view(), "result": results.get(f.key)} for f in forks], calls=calls, missed=missed,
                      same=counts[SAME], differs=counts[DIFFERS], asked=counts[ASKED],
                      **_of_jev(decision))
    if not new:
        return False                     # another check-in of the team ended meanwhile and worked it out too
    # `rules`, not `version`: every line has the service's own version under that name
    log.info("ai_checkin_graph", checkin_id=stored.checkin_id, kind=stored.kind, rules=checkin_graph.VERSION,
             same=counts[SAME], differs=counts[DIFFERS], asked=counts[ASKED], missed=missed, cost_micros=_cost(decision),
             forks=[_line(f, results.get(f.key)) for f in forks],
             calls=[" ".join(f"{k}={v}" for k, v in call.items() if k not in ("decision_id", "area")) for call in calls])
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
