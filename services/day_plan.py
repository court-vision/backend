"""
The day's lineup from the features service ("Facts in Python, processing in Rust", step 4a):
the fill (Optimize today, auto-lineup and its email, the daily actions, Dime's fill), IR's moves
and the late-scratch reaction, planned by the service's port of `lineup_planner`
(`POST /v1/day/plan`, the features repo's `fantasy/src/day.rs`) and ordered by the pricing
engine's prices for the day in place of the board's stored averages.

The planner's rules are the same (tiers, chains of shifts, IR housekeeping, `ir_first`, the
reaction); only the order among players changed. A player the engine prices is worth what it
expects him to score on the board's day (his night's line under the league's weights, times the
chance he plays) when his team plays that day, and what it expects per game ahead when it
doesn't; IR's choices read the second. A player it doesn't price keeps the board's value.

The backend keeps what is per user or a fact: the board read from ESPN, our availability
verdicts on it, Dime's holds turned into the two lists the fill reads (`pinned`: locked for the
day; `sitting`: Dime expects him to miss it, so he is out for the fill; `steering.steer_fill`'s
rules), every check of a move (`validate_moves`) and every write.

- `plan` asks for the parts named and answers in the planner's own types (`Plan`, `IrAction`).
  When the service isn't set up, refuses the board, or fails (`fantasy_client.answer`: logged,
  and a `failed` row on the Latency page), the Python planner answers, as before (`source`
  "python"). A category league sends no weights: its players keep the board's category value.
- Each Rust answer is compared with the Python planner's on the same board (microseconds) and
  logged `day_plan_compared`, so the first days show where the engine's order changed a plan.
- The Python planner stays as the fallback until the plan's step 7.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, Mapping, Optional, Sequence

from core.logging import get_logger
from db.base import run_db
from services import fantasy_client, optimizer_client, steering
from services.lineup_editor_service import planner_players, slot_counts_of
from services.lineup_planner import (
    ACTIVE_SLOT_IDS,
    BENCH_SLOT_ID,
    DOUBTFUL_STATUSES,
    IR_SLOT_ID,
    IR_STATUSES,
    OUT_STATUSES,
    UNTOUCHABLE_SLOT_IDS,
    IrAction,
    Move,
    Plan,
    PlannerPlayer,
    Unfilled,
    ir_first,
    plan_ir,
    plan_reaction,
    plays_today,
)

log = get_logger("day_plan")

KIND = "day_plan"
Statuses = Literal["espn", "verdicts"]
STATUSES = ("espn", "verdicts")


@dataclass(frozen=True)
class DayPlan:
    """The parts asked of one board (None for a part not asked)."""

    fill: Optional[Plan] = None
    ir: Optional[tuple[IrAction, ...]] = None
    reaction: Optional[Plan] = None
    source: str = "python"                # rust | python
    engine_as_of: Optional[str] = None    # the engine morning Rust priced from (None: stored values)


def rules() -> dict[str, Any]:
    """The board's vocabulary as cv-core spells it, so the service copies none of it."""
    return {
        "active": sorted(ACTIVE_SLOT_IDS), "bench": BENCH_SLOT_ID, "ir": IR_SLOT_ID,
        "untouchable": sorted(UNTOUCHABLE_SLOT_IDS), "out": sorted(OUT_STATUSES),
        "ir_statuses": sorted(IR_STATUSES), "doubtful": sorted(DOUBTFUL_STATUSES),
    }


def held(holds: Sequence[steering.Hold], players: Sequence[PlannerPlayer],
         day: Optional[date]) -> tuple[list[int], list[int]]:
    """Dime's holds as the fill reads them on `day`: (pinned, sitting) ESPN ids, as `steer_fill`
    decides them (a pin wins over an expected miss there, and the service keeps that order)."""
    if day is None or not holds:
        return [], []
    pinned = sorted({h.player_id for h in steering.on_day(holds, day, steering.PIN)})
    sitting = [p.player_id for p in players if steering.share_on(holds, p.player_id, day) <= 0]
    return pinned, sitting


def request(state: Any, espn: Sequence[PlannerPlayer], verdict: Sequence[PlannerPlayer], *, day: date,
            weights: Optional[Mapping[str, float]], pinned: Sequence[int], sitting: Sequence[int],
            fill: Optional[Statuses], ir_first_: bool, ir: Optional[Statuses], reaction: Optional[int],
            reaction_on: Statuses) -> dict[str, Any]:
    """One board as the service takes it (`fantasy::day::DayRequest`)."""
    players = []
    for lp, e, v in zip(state.players, espn, verdict):
        row: dict[str, Any] = {
            "player_id": int(e.player_id), "nba_id": lp.nba_player_id, "name": e.name, "slot_id": int(e.slot_id),
            "eligible_slot_ids": sorted(int(s) for s in e.eligible_slot_ids), "has_game": bool(e.has_game),
            "locked": bool(e.locked), "injured": bool(e.injured), "game_note": e.game_note,
            "status": e.injury_status, "value": float(e.value or 0.0),
        }
        if (v.injury_status, v.previous_status) != (e.injury_status, e.previous_status):
            row["verdict"] = {"status": v.injury_status, "previous": v.previous_status}
        players.append(row)
    body: dict[str, Any] = {
        "day": day.isoformat(), "weights": dict(weights) if weights is not None else None, "rules": rules(),
        "slot_counts": {str(k): int(n) for k, n in slot_counts_of(state).items()}, "players": players,
        "pinned": list(pinned), "sitting": list(sitting),
    }
    if fill is not None:
        body["fill"] = {"statuses": fill, "ir_first": bool(ir_first_)}
    if ir is not None:
        body["ir"] = {"playing": ir}
    if reaction is not None:
        body["reaction"] = {"trigger_player_id": int(reaction), "statuses": reaction_on}
    return body


def python_plan(espn: Sequence[PlannerPlayer], verdict: Sequence[PlannerPlayer], counts: Mapping[int, int], *,
                day: Optional[date], holds: Sequence[steering.Hold], fill: Optional[Statuses], ir_first_: bool,
                ir: Optional[Statuses], reaction: Optional[int], reaction_on: Statuses) -> DayPlan:
    """The same parts from the Python planner, on the board's own values."""
    on = {"espn": list(espn), "verdicts": list(verdict)}
    ir_plan = plan_ir(on["espn"], counts, playing=plays_today(on[ir])) if ir is not None else None
    filled = None
    if fill is not None:
        board = on[fill]
        if ir_first_ and ir_plan is not None:
            board = ir_first(board, ir_plan)
        filled = steering.fill_with(board, counts, holds, day)
    reacted = plan_reaction(on[reaction_on], counts, reaction) if reaction is not None else None
    return DayPlan(fill=filled, ir=tuple(ir_plan) if ir_plan is not None else None, reaction=reacted)


# ------------------------------- the answer ------------------------------- #


def _move(m: Mapping[str, Any], ids: frozenset[int]) -> Move:
    player_id = int(m["player_id"])
    if player_id not in ids:
        raise ValueError(f"a move for player {player_id}, who is not on the board")
    note = m.get("note")
    if note is not None and not isinstance(note, str):
        raise TypeError("a move's note is not text")
    role = m["role"]
    if role not in ("start", "bench", "shift"):
        raise ValueError(f"a move with role {role!r}")
    return Move(player_id, int(m["from_slot_id"]), int(m["to_slot_id"]), role=role, note=note)


def _plan(p: Mapping[str, Any], ids: frozenset[int]) -> Plan:
    summary = p["summary"]
    if not isinstance(summary, str):
        raise TypeError("a plan's summary is not text")
    return Plan(
        moves=tuple(_move(m, ids) for m in p["moves"]),
        unfilled=tuple(Unfilled(int(u["player_id"]), str(u["name"]), int(u["slot_id"]), str(u["reason"]))
                       for u in p["unfilled"]),
        summary=summary,
    )


def _ir(a: Mapping[str, Any], ids: frozenset[int]) -> IrAction:
    kind = a["kind"]
    if kind not in ("ir_in", "ir_out"):
        raise ValueError(f"an IR action of kind {kind!r}")
    move = a.get("move")
    blocked = a.get("blocked_reason")
    return IrAction(kind=kind, player_id=int(a["player_id"]), move=_move(move, ids) if move is not None else None,
                    blocked_reason=str(blocked) if blocked is not None else None)


def read_answer(answer: Mapping[str, Any], *, ids: frozenset[int], fill: bool, ir: bool,
                reaction: bool) -> DayPlan:
    """The service's answer in the planner's types; raises (ValueError, KeyError, TypeError) on one
    that doesn't read back or lacks a part asked for."""
    def part(name: str, asked: bool) -> Any:
        found = answer.get(name)
        if asked and found is None:
            raise ValueError(f"an answer without its {name}")
        return found if asked else None

    f, i, r = part("fill", fill), part("ir", ir), part("reaction", reaction)
    engine = answer.get("engine")
    as_of = engine.get("as_of") if isinstance(engine, dict) else None
    return DayPlan(
        fill=_plan(f, ids) if f is not None else None,
        ir=tuple(_ir(a, ids) for a in i) if i is not None else None,
        reaction=_plan(r, ids) if r is not None else None,
        source="rust",
        engine_as_of=as_of if isinstance(as_of, str) else None,
    )


def _weights(league_info: Any, state: Any) -> Optional[dict[str, float]]:
    """The board's points weights (None: a category board, whose players keep their values). Sync."""
    if any(getattr(p, "value_kind", "fpts") != "fpts" for p in state.players):
        return None
    return fantasy_client.board_weights(league_info)


def _compare(rust: DayPlan, python: DayPlan, answer: Mapping[str, Any], ctx: Mapping[str, Any]) -> None:
    values = answer.get("values") or ()
    log.info("day_plan_compared", engine_as_of=rust.engine_as_of,
             projected=sum(1 for v in values if isinstance(v, dict) and v.get("projected")),
             fill_same=rust.fill == python.fill if rust.fill is not None else None,
             fill_moves=len(rust.fill.moves) if rust.fill is not None else None,
             python_fill_moves=len(python.fill.moves) if python.fill is not None else None,
             ir_same=rust.ir == python.ir if rust.ir is not None else None,
             reaction_same=rust.reaction == python.reaction if rust.reaction is not None else None,
             **ctx)


async def plan(state: Any, league_info: Any, *, day: Optional[date] = None,
               verdicts: Optional[Mapping[int, tuple[str, Optional[str]]]] = None,
               holds: Sequence[steering.Hold] = (), fill: Optional[Statuses] = None, ir_first_: bool = False,
               ir: Optional[Statuses] = None, reaction: Optional[int] = None, reaction_on: Statuses = "verdicts",
               context: Optional[Mapping[str, Any]] = None) -> DayPlan:
    """The parts asked of a board (`state`, a `LineupState`) on `day` (by default the board's own):

    - `fill`: the fill with Dime's `holds`, on ESPN's statuses or our `verdicts` (NBA id ->
      (verdict, previous), as `planner_players` takes them); `ir_first_` plans it on `ir_first`'s
      board (needs `ir`)
    - `ir`: `plan_ir` on ESPN's statuses, with who plays today read from ESPN's or our verdicts
    - `reaction`: `plan_reaction` for that ESPN player id, on `reaction_on`'s statuses

    Rust plans it on the engine's prices; Python when Rust can't (see the module docstring)."""
    if fill not in (None, *STATUSES) or ir not in (None, *STATUSES) or reaction_on not in STATUSES:
        raise ValueError("statuses are 'espn' or 'verdicts'")
    if ir_first_ and ir is None:
        raise ValueError("a fill on IR's board needs the IR ask")
    if day is None and getattr(state, "nba_date", None):
        day = date.fromisoformat(state.nba_date)
    espn = planner_players(state)
    verdict = planner_players(state, dict(verdicts)) if verdicts else espn
    counts = slot_counts_of(state)
    asked = dict(fill=fill, ir_first_=ir_first_, ir=ir, reaction=reaction, reaction_on=reaction_on)
    python = python_plan(espn, verdict, counts, day=day, holds=holds, **asked)
    if day is None or KIND not in fantasy_client.RUST_ANSWERS or not optimizer_client.enabled():
        return python

    ctx = {"players": len(espn), **(context or {})}
    try:
        weights = await run_db("day_plan.weights", _weights, league_info, state)
    except Exception as exc:  # the weights order the plan; without them Python's plan stands
        log.warning("day_plan_weights_failed", error=f"{type(exc).__name__}: {exc}", **ctx)
        return python
    pinned, sitting = held(holds, espn, day)
    body = request(state, espn, verdict, day=day, weights=weights, pinned=pinned, sitting=sitting, **asked)
    ids = frozenset(p.player_id for p in espn)
    parts = dict(fill=fill is not None, ir=ir is not None, reaction=reaction is not None)
    answer = await asyncio.to_thread(fantasy_client.answer, KIND, body, ctx,
                                     check=lambda a: read_answer(a, ids=ids, **parts))
    if answer is None:
        return python
    rust = read_answer(answer, ids=ids, **parts)
    _compare(rust, python, answer, ctx)
    return rust
