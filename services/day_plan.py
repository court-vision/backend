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
  "python"). A category league sends its categories (step 7b): a player the engine prices is worth
  the category value of his night's line, the scale of the board's stored category values.
- A Rust answer is used only if the Week desk's own check (`validate_moves`) would send it on the
  board as ESPN has it (`read_answer`); otherwise it is a failed call too. A timeout pauses the
  asks for a minute, so a late-scratch pass over many teams doesn't wait it out for each.
- Each Rust answer is compared with the Python planner's on the same board (microseconds) and
  logged `day_plan_compared`, so the first days show where the engine's order changed a plan.
- The Python planner stays as the fallback until the plan's step 7.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Literal, Mapping, Optional, Sequence

import httpx

from core.errors import BadRequestError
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
    move_error,
    plan_ir,
    plan_reaction,
    plays_today,
    validate_moves,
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
            reaction_on: Statuses, categories: Optional[Sequence[Mapping[str, Any]]] = None) -> dict[str, Any]:
    """One board as the service takes it (`fantasy::day::DayRequest`): a points league's `weights`,
    or a category league's `categories`."""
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
    if categories is not None:
        body["categories"] = [dict(c) for c in categories]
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


def _list(value: Any, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise TypeError(f"{what} is not a list")
    return value


def _plan(p: Mapping[str, Any], ids: frozenset[int]) -> Plan:
    summary = p["summary"]
    if not isinstance(summary, str):
        raise TypeError("a plan's summary is not text")
    return Plan(
        moves=tuple(_move(m, ids) for m in _list(p["moves"], "a plan's moves")),
        unfilled=tuple(Unfilled(int(u["player_id"]), str(u["name"]), int(u["slot_id"]), str(u["reason"]))
                       for u in _list(p["unfilled"], "a plan's unfilled slots")),
        summary=summary,
    )


def _ir(a: Mapping[str, Any], ids: frozenset[int]) -> IrAction:
    kind = a["kind"]
    if kind not in ("ir_in", "ir_out"):
        raise ValueError(f"an IR action of kind {kind!r}")
    player_id = int(a["player_id"])
    if player_id not in ids:
        raise ValueError(f"an IR action for player {player_id}, who is not on the board")
    move = _move(a["move"], ids) if a.get("move") is not None else None
    if move is not None and move.player_id != player_id:
        raise ValueError(f"an IR action for player {player_id} that moves another")
    blocked = a.get("blocked_reason")
    return IrAction(kind=kind, player_id=player_id, move=move,
                    blocked_reason=str(blocked) if blocked is not None else None)


def net_moves(players: Sequence[PlannerPlayer], moves: Sequence[Move]) -> list[Move]:
    """A plan's moves, made one after another, as the one transaction they add up to: each player
    from where he stands to where he ends (the fill may move one player in two chains). Every move
    is sent as it is, so each one is checked on its own too (`move_error` from where its player
    stands by then: not locked, eligible for its slot); raises on the first that fails."""
    by_id = {p.player_id: p for p in players}
    at = {p.player_id: p.slot_id for p in players}
    first: dict[int, int] = {}
    for m in moves:
        player = by_id.get(m.player_id)
        if player is None:
            raise ValueError(f"a move for player {m.player_id}, who is not on the board")
        error = move_error(player, m, at=at[m.player_id])
        if error is not None:
            raise ValueError(f"{error.code} {error.message}")
        first.setdefault(m.player_id, m.from_slot_id)
        at[m.player_id] = m.to_slot_id
    return [Move(pid, slot, at[pid]) for pid, slot in first.items() if at[pid] != slot]


def _sendable(players: Sequence[PlannerPlayer], counts: Mapping[int, int], moves: Sequence[Move], what: str) -> None:
    """Raises unless `moves` pass the Week desk's own check of one transaction (`validate_moves`)."""
    errors = validate_moves(players, counts, net_moves(players, moves))
    if errors:
        raise ValueError(f"{what}: " + "; ".join(f"{e.code} {e.message}" for e in errors[:3]))


def _one_chain(moves: Sequence[Move], trigger: Optional[int]) -> None:
    """Raises unless a reaction's moves are the one chain `plan_reaction` makes (`_apply_path`): a
    bench player starts, each move after leaves the slot the one before it entered, only the last
    may go to the bench, and the player it answers is the one who starts or the one benched."""
    first, last = moves[0], moves[-1]
    if first.from_slot_id != BENCH_SLOT_ID:
        raise ValueError("a reaction that doesn't start from the bench")
    for before, m in zip(moves, moves[1:]):
        if before.to_slot_id not in ACTIVE_SLOT_IDS or m.from_slot_id != before.to_slot_id:
            raise ValueError(f"a reaction whose move of player {m.player_id} is outside its chain")
    if trigger != first.player_id and not (trigger == last.player_id and last.to_slot_id == BENCH_SLOT_ID):
        raise ValueError(f"a reaction that neither starts nor benches player {trigger}")


def read_answer(answer: Mapping[str, Any], *, espn: Sequence[PlannerPlayer], counts: Mapping[int, int],
                pinned: Sequence[int] = (), fill: bool, ir_first_: bool = False, ir: bool,
                reaction: Optional[int]) -> DayPlan:
    """The service's answer in the planner's types. Raises (ValueError, KeyError, TypeError) on one
    that doesn't read back, lacks a part asked for, or that the Week desk's check would refuse on the
    board as ESPN has it: the fill and the reaction each as one transaction, every IR move on its
    own, and a reaction that moves anyone is the one chain that answers its player. The fill never moves Dime's
    pins, nor (`ir_first_`) a bench player the answer's IR sends to IR, as `ir_first` plans it."""
    ids = frozenset(p.player_id for p in espn)

    def part(name: str, asked: bool) -> Any:
        found = answer.get(name)
        if asked and found is None:
            raise ValueError(f"an answer without its {name}")
        return found if asked else None

    f, i, r = part("fill", fill), part("ir", ir), part("reaction", reaction is not None)
    engine = answer.get("engine")
    as_of = engine.get("as_of") if isinstance(engine, dict) else None
    planned = DayPlan(
        fill=_plan(f, ids) if f is not None else None,
        ir=tuple(_ir(a, ids) for a in _list(i, "IR's actions")) if i is not None else None,
        reaction=_plan(r, ids) if r is not None else None,
        source="rust",
        engine_as_of=as_of if isinstance(as_of, str) else None,
    )
    if planned.fill is not None:
        bound = ({a.player_id for a in planned.ir or () if a.kind == "ir_in" and a.move is not None}
                 if ir_first_ else set())
        held_board = [replace(p, locked=True)
                      if p.player_id in pinned or (p.player_id in bound and p.slot_id == BENCH_SLOT_ID) else p
                      for p in espn]
        _sendable(held_board, counts, planned.fill.moves, "the fill")
    for action in planned.ir or ():
        if action.move is not None:
            _sendable(espn, counts, [action.move], "an IR move")
    if planned.reaction is not None and planned.reaction.moves:
        _one_chain(planned.reaction.moves, reaction)
        _sendable(espn, counts, planned.reaction.moves, "the reaction")
    return planned


def _scoring(league_info: Any, state: Any) -> dict[str, Any]:
    """The scoring the board's values are under, as the service takes it: points weights, or a
    category board's categories. A board whose values aren't on that scoring (category values under
    points weights, say) sends neither, and its players keep their values. Sync."""
    scoring = fantasy_client.board_scoring(league_info)
    categories = "categories" in scoring
    if any((getattr(p, "value_kind", "fpts") == "cat_value") != categories for p in state.players):
        return {"weights": None}
    return scoring


def _compare(rust: DayPlan, python: DayPlan, answer: Mapping[str, Any], ctx: Mapping[str, Any]) -> None:
    """Log the Rust plan beside Python's. Never raises: it only reports."""
    try:
        _log_compared(rust, python, answer, ctx)
    except Exception as exc:
        log.warning("day_plan_compare_failed", error=f"{type(exc).__name__}: {exc}", **ctx)


def _log_compared(rust: DayPlan, python: DayPlan, answer: Mapping[str, Any], ctx: Mapping[str, Any]) -> None:
    values = answer.get("values")
    values = values if isinstance(values, list) else ()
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

    if time.monotonic() < _paused_until:
        return python
    ctx = {"players": len(espn), **(context or {})}
    try:
        scoring = await run_db("day_plan.scoring", _scoring, league_info, state)
    except Exception as exc:  # the scoring orders the plan; without it Python's plan stands
        optimizer_client.answer_failed(KIND, exc, ctx)
        return python
    pinned, sitting = held(holds, espn, day)
    body = request(state, espn, verdict, day=day, weights=scoring.get("weights"), pinned=pinned, sitting=sitting,
                   categories=scoring.get("categories"), **asked)
    parts = dict(espn=espn, counts=counts, pinned=pinned, fill=fill is not None, ir_first_=ir_first_,
                 ir=ir is not None, reaction=reaction)
    try:
        answer = await asyncio.to_thread(fantasy_client.answer, KIND, body, ctx,
                                         check=lambda a: read_answer(a, **parts), on_failure=_pause_on_timeout)
    except BadRequestError as exc:   # a refusal with a code: the day is still Python's to plan
        optimizer_client.answer_failed(KIND, exc, ctx)
        return python
    if answer is None:
        return python
    rust = read_answer(answer, **parts)
    _compare(rust, python, answer, ctx)
    return rust


# A service that times out is not asked again for a while: a late-scratch pass answers its teams one
# after another, and each would otherwise wait out the timeout before Python plans. A refused board
# or any other failure doesn't pause the asks.
PAUSE_AFTER_TIMEOUT_S = 60.0
_paused_until = 0.0


def _pause_on_timeout(exc: Exception) -> None:
    global _paused_until
    if isinstance(exc, httpx.TimeoutException):
        _paused_until = time.monotonic() + PAUSE_AFTER_TIMEOUT_S
        log.warning("day_plan_paused", seconds=PAUSE_AFTER_TIMEOUT_S, error=type(exc).__name__)
