"""
The day's lineup from the features service ("Facts in Python, processing in Rust", step 4a):
the fill (Optimize today, auto-lineup and its email, the daily actions, Dime's fill), IR's moves
and the late-scratch reaction, planned by the service's port of the lineup planner
(`POST /v1/day/plan`, the features repo's `fantasy/src/day.rs`) and ordered by the pricing
engine's prices for the day in place of the board's stored averages.

The planner's rules are `lineup_planner`'s (tiers, chains of shifts, IR housekeeping, IR before
a start, the reaction); only the order among players changed. A player the engine prices is worth what it
expects him to score on the board's day (his night's line under the league's weights, times the
chance he plays) when his team plays that day, and what it expects per game ahead when it
doesn't; IR's choices read the second. A player it doesn't price keeps the board's value.

The backend keeps what is per user or a fact: the board read from ESPN, our availability
verdicts on it, Dime's holds turned into the two lists the fill reads (`pinned`: locked for the
day; `sitting`: Dime expects him to miss it, so he is out for the fill; `held`), every check
of a move (`validate_moves`) and every write.

- `plan` asks for the parts named and answers in the planner's own types (`Plan`, `IrAction`).
  A category league sends its categories (step 7b): a player the engine prices is worth the
  category value of his night's line, the scale of the board's stored category values.
- An answer is used only if the Week desk's own check (`validate_moves`) would send it on the
  board as ESPN has it (`read_answer`); otherwise it is a failed call too.
- A call the service can't answer (not set up, refused, failed, an answer it can't use)
  raises `fantasy_client.unavailable()` (503, logged and a `failed` row on the Latency page): the
  desk shows the error, Dime says it couldn't plan, a job leaves the team for its next run. The
  Python planner that answered before is gone (step 7c). A timeout pauses the asks for a minute,
  so a late-scratch pass over many teams doesn't wait it out for each.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Mapping, Optional, Sequence

from typestry import features

from cv_core.errors import BadRequestError
from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport, sport_of
from db.base import run_db
from services.numbers import fantasy_client
from services.moves import steering
from services.scoring.limits import board_limit
from services.moves.lineup_editor_service import planner_players, slot_counts_of
from services.leagues.lineup_planner import (
    DOUBTFUL_STATUSES,
    IR_STATUSES,
    OUT_STATUSES,
    IrAction,
    Move,
    Plan,
    PlannerPlayer,
    Unfilled,
    move_error,
    untouchable_slot_ids,
    validate_moves,
)

log = get_logger("day_plan")

KIND = features.DAY_PLAN.name
STATUSES = ("espn", "verdicts")


@dataclass(frozen=True)
class DayPlan:
    """The parts asked of one board (None for a part not asked)."""

    fill: Optional[Plan] = None
    ir: Optional[tuple[IrAction, ...]] = None
    reaction: Optional[Plan] = None
    engine_as_of: Optional[str] = None    # the engine morning Rust priced from (None: stored values)


def rules(sport: Sport = NBA) -> features.BoardRules:
    """The board's vocabulary as cv-core spells it, so the service copies none of it."""
    return {
        "active": sorted(sport.active_slot_ids), "bench": sport.bench_slot_id, "ir": sport.ir_slot_id,
        "untouchable": sorted(untouchable_slot_ids(sport)), "out": sorted(OUT_STATUSES),
        "ir_statuses": sorted(IR_STATUSES), "doubtful": sorted(DOUBTFUL_STATUSES),
    }


def held(holds: Sequence[steering.Hold], players: Sequence[PlannerPlayer],
         day: Optional[date]) -> tuple[list[int], list[int]]:
    """Dime's holds as the fill reads them on `day`: (pinned, sitting) ESPN ids (a pin wins over
    an expected miss, and the service keeps that order). A pin binds only a player who has a game
    that day and isn't out: on an off night, or once he is ruled out, it would only stop the fill
    filling his spot (a starter) or do nothing (a bench player), so the fill is free to move him."""
    if day is None or not holds:
        return [], []
    plays = {p.player_id for p in players if p.has_game and not p.is_out}
    pinned = sorted({h.player_id for h in steering.on_day(holds, day, steering.PIN)} & plays)
    sitting = [p.player_id for p in players if steering.share_on(holds, p.player_id, day) <= 0]
    return pinned, sitting


def request(state: Any, espn: Sequence[PlannerPlayer], verdict: Sequence[PlannerPlayer], *, day: date,
            weights: Optional[Mapping[str, float]], pinned: Sequence[int], sitting: Sequence[int],
            fill: Optional[features.Statuses], ir_first_: bool, ir: Optional[features.Statuses],
            reaction: Optional[int], reaction_on: features.Statuses,
            categories: Optional[Sequence[features.Category]] = None,
            paid: Optional[fantasy_client.SportScoring] = None) -> features.DayRequest:
    """One board as the service takes it: a points league's `weights`, or a category league's
    `categories`."""
    players: list[features.DayPlayer] = []
    for lp, e, v in zip(state.players, espn, verdict):
        row: features.DayPlayer = {
            "player_id": int(e.player_id), "nba_id": lp.nba_player_id, "name": e.name, "slot_id": int(e.slot_id),
            "eligible_slot_ids": sorted(int(s) for s in e.eligible_slot_ids), "has_game": bool(e.has_game),
            "locked": bool(e.locked), "injured": bool(e.injured), "game_note": e.game_note,
            "status": e.injury_status, "value": float(e.value or 0.0),
        }
        if (v.injury_status, v.previous_status) != (e.injury_status, e.previous_status):
            row["verdict"] = {"status": v.injury_status, "previous": v.previous_status}
        players.append(row)
    body: features.DayRequest = {
        "day": day.isoformat(), "weights": dict(weights) if weights is not None else None, "rules": rules(sport_of(state)),
        "slot_counts": {str(k): int(n) for k, n in slot_counts_of(state).items()}, "players": players,
        "pinned": list(pinned), "sitting": list(sitting),
    }
    if paid and "sport" in paid:
        body["sport"] = paid["sport"]
    if paid and "position_weights" in paid:
        body["position_weights"] = paid["position_weights"]
    if categories is not None:
        body["categories"] = list(categories)
    limit = board_limit(state)
    if limit is not None:
        body["limit"] = limit
    if fill is not None:
        body["fill"] = {"statuses": fill, "ir_first": bool(ir_first_)}
    if ir is not None:
        body["ir"] = {"playing": ir}
    if reaction is not None:
        body["reaction"] = {"trigger_player_id": int(reaction), "statuses": reaction_on}
    return body


# ------------------------------- the answer ------------------------------- #


def _move(m: features.DayMove, ids: frozenset[int]) -> Move:
    if m["player_id"] not in ids:
        raise ValueError(f"a move for player {m['player_id']}, who is not on the board")
    if m["role"] not in ("start", "bench", "shift"):        # any text, as far as the contract says
        raise ValueError(f"a move with role {m['role']!r}")
    return Move(m["player_id"], m["from_slot_id"], m["to_slot_id"], role=m["role"], note=m["note"])


def _plan(p: features.DayPlan, ids: frozenset[int]) -> Plan:
    return Plan(moves=tuple(_move(m, ids) for m in p["moves"]),
                unfilled=tuple(Unfilled(u["player_id"], u["name"], u["slot_id"], u["reason"]) for u in p["unfilled"]),
                summary=p["summary"])


def _ir(a: features.IrAction, ids: frozenset[int]) -> IrAction:
    if a["kind"] not in ("ir_in", "ir_out"):                # any text, as far as the contract says
        raise ValueError(f"an IR action of kind {a['kind']!r}")
    if a["player_id"] not in ids:
        raise ValueError(f"an IR action for player {a['player_id']}, who is not on the board")
    move = _move(a["move"], ids) if a["move"] is not None else None
    if move is not None and move.player_id != a["player_id"]:
        raise ValueError(f"an IR action for player {a['player_id']} that moves another")
    return IrAction(kind=a["kind"], player_id=a["player_id"], move=move, blocked_reason=a["blocked_reason"])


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


def _one_chain(moves: Sequence[Move], trigger: Optional[int], sport: Sport = NBA) -> None:
    """Raises unless a reaction's moves are the one chain the planner's reaction makes: a
    bench player starts, each move after leaves the slot the one before it entered, only the last
    may go to the bench, and the player it answers is the one who starts or the one benched."""
    first, last = moves[0], moves[-1]
    if first.from_slot_id != sport.bench_slot_id:
        raise ValueError("a reaction that doesn't start from the bench")
    for before, m in zip(moves, moves[1:]):
        if before.to_slot_id not in sport.active_slot_ids or m.from_slot_id != before.to_slot_id:
            raise ValueError(f"a reaction whose move of player {m.player_id} is outside its chain")
    if trigger != first.player_id and not (trigger == last.player_id and last.to_slot_id == sport.bench_slot_id):
        raise ValueError(f"a reaction that neither starts nor benches player {trigger}")


def read_answer(answer: features.DayAnswer, *, espn: Sequence[PlannerPlayer], counts: Mapping[int, int],
                pinned: Sequence[int] = (), fill: bool, ir_first_: bool = False, ir: bool,
                reaction: Optional[int]) -> DayPlan:
    """The service's answer in the planner's types. Raises ValueError on one that lacks a part asked
    for, or that the Week desk's check would refuse on the board as ESPN has it: the fill and the
    reaction each as one transaction, every IR move on its own, and a reaction that moves anyone is
    the one chain that answers its player. The fill never moves Dime's pins, nor (`ir_first_`) a
    bench player the answer's IR sends to IR, as `ir_first` plans it."""
    ids = frozenset(p.player_id for p in espn)
    f = answer["fill"] if fill else None
    i = answer["ir"] if ir else None
    r = answer["reaction"] if reaction is not None else None
    for part, asked, found in (("fill", fill, f), ("ir", ir, i), ("reaction", reaction is not None, r)):
        if asked and found is None:
            raise ValueError(f"an answer without its {part}")
    engine = answer["engine"]
    planned = DayPlan(
        fill=_plan(f, ids) if f is not None else None,
        ir=tuple(_ir(a, ids) for a in i) if i is not None else None,
        reaction=_plan(r, ids) if r is not None else None,
        engine_as_of=engine["as_of"] if engine is not None else None,
    )
    if planned.fill is not None:
        bound = ({a.player_id for a in planned.ir or () if a.kind == "ir_in" and a.move is not None}
                 if ir_first_ else set())
        held_board = [replace(p, locked=True)
                      if p.player_id in pinned or (p.player_id in bound and p.slot_id == p.sport.bench_slot_id) else p
                      for p in espn]
        _sendable(held_board, counts, planned.fill.moves, "the fill")
    for action in planned.ir or ():
        if action.move is not None:
            _sendable(espn, counts, [action.move], "an IR move")
    if planned.reaction is not None and planned.reaction.moves:
        _one_chain(planned.reaction.moves, reaction, espn[0].sport)
        _sendable(espn, counts, planned.reaction.moves, "the reaction")
    return planned


def _scoring(league_info: Any, state: Any) -> Optional[fantasy_client.Scoring]:
    """The scoring the board's values are under, as the service takes it: points weights, or a
    category board's categories. A board whose values aren't on that scoring (category values under
    points weights, say) sends neither (None), and its players keep their values. Sync."""
    scoring = fantasy_client.board_scoring(league_info)
    categories = "categories" in scoring
    if any((getattr(p, "value_kind", "fpts") == "cat_value") != categories for p in state.players):
        return None
    return scoring


async def plan(state: Any, league_info: Any, *, day: Optional[date] = None,
               verdicts: Optional[Mapping[int, tuple[str, Optional[str]]]] = None,
               holds: Sequence[steering.Hold] = (), fill: Optional[features.Statuses] = None,
               ir_first_: bool = False, ir: Optional[features.Statuses] = None, reaction: Optional[int] = None,
               reaction_on: features.Statuses = "verdicts",
               context: Optional[Mapping[str, Any]] = None) -> DayPlan:
    """The parts asked of a board (`state`, a `LineupState`) on `day` (by default the board's own):

    - `fill`: the fill with Dime's `holds`, on ESPN's statuses or our `verdicts` (NBA id ->
      (verdict, previous), as `planner_players` takes them); `ir_first_` plans it on the board
      IR's moves leave (needs `ir`)
    - `ir`: IR's moves on ESPN's statuses, with who plays today read from ESPN's or our verdicts
    - `reaction`: the reaction for that ESPN player id, on `reaction_on`'s statuses

    Planned by the service on the engine's prices; raises `fantasy_client.unavailable()` when it
    can't (see the module docstring)."""
    if fill not in (None, *STATUSES) or ir not in (None, *STATUSES) or reaction_on not in STATUSES:
        raise ValueError("statuses are 'espn' or 'verdicts'")
    if ir_first_ and ir is None:
        raise ValueError("a fill on IR's board needs the IR ask")
    if day is None and getattr(state, "nba_date", None):
        day = date.fromisoformat(state.nba_date)
    if day is None:
        raise BadRequestError("LINEUP_NO_DAY", "This board has no game day, so there is nothing to plan.")
    espn = planner_players(state)
    verdict = planner_players(state, dict(verdicts)) if verdicts else espn
    counts = slot_counts_of(state)
    ctx = {"players": len(espn), **(context or {})}
    if time.monotonic() < _paused_until:  # turned away unasked; recorded like any failure
        raise fantasy_client.failed(KIND, fantasy_client.Paused("a timeout within the last minute"), ctx)
    try:
        scoring = await run_db("day_plan.scoring", _scoring, league_info, state)
    except Exception as exc:  # the scoring orders the plan
        raise fantasy_client.failed_here(KIND, exc, ctx) from None
    # A pin binds by the statuses the fill plans with (our verdicts where it asks for them)
    pinned, sitting = held(holds, verdict if fill == "verdicts" else espn, day)
    body = request(state, espn, verdict, day=day, weights=scoring["weights"] if scoring else None,
                   categories=scoring.get("categories") if scoring else None, pinned=pinned, sitting=sitting,
                   fill=fill, ir_first_=ir_first_, ir=ir, reaction=reaction, reaction_on=reaction_on, paid=fantasy_client.paid_part(scoring, sport_of(state)))

    def read(answer: features.DayAnswer) -> DayPlan:
        return read_answer(priced(answer, state), espn=espn, counts=counts, pinned=pinned, fill=fill is not None,
                           ir_first_=ir_first_, ir=ir is not None, reaction=reaction)

    return read(await asyncio.to_thread(fantasy_client.answer, features.DAY_PLAN, body, ctx, check=read,
                                        on_failure=_pause_on_timeout))


def priced(answer: features.DayAnswer, state: Any) -> features.DayAnswer:
    """`answer` when its order rests on prices. Without its engine state the service plans on the
    board's values, which are the engine's own since step 7e (`value_source` "engine"); a board
    whose prices couldn't be read has none, so that plan would order its players by nothing and
    could bench a star. It is a failed call: nothing is written from it, and a job leaves the
    team for its next run."""
    if answer["engine"] is None and not any(getattr(p, "value_source", None) for p in state.players):
        raise ValueError("a plan on no prices: the engine had no state and the board has none")
    return answer


# A service that times out is not asked again for a while: a late-scratch pass answers its teams one
# after another, and each would otherwise wait out the timeout. A refused board
# or any other failure doesn't pause the asks.
PAUSE_AFTER_TIMEOUT_S = 60.0
_paused_until = 0.0


def _pause_on_timeout(exc: Exception) -> None:
    global _paused_until
    if isinstance(exc, fantasy_client.TimedOut):
        _paused_until = time.monotonic() + PAUSE_AFTER_TIMEOUT_S
        log.warning("day_plan_paused", seconds=PAUSE_AFTER_TIMEOUT_S, error=type(exc).__name__)
