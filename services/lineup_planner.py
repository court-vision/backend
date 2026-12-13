"""
Fill-only lineup planner. Pure: no I/O, no settings, no ORM.

Given today's roster (slot, eligibility, lock, game, injury, value) and the
league's slot counts, produce the fewest moves that put bench players with a
game into slots that are empty or held by players who cannot score today.

Tiers decide who may displace whom:

    A  has a game, not OUT or DOUBTFUL   never displaced (an upgraded doubtful is A)
    A2 has a game, DOUBTFUL              displaced only by a tier-A bench player
    B  has a game but is OUT             kept (the status may flip before tip), displaced
                                         only by a tier-A or A2 bench player
    C  no game today                     displaced by any A, A2 or B bench player

An "upgraded doubtful" is a DOUBTFUL player whose previous status was OUT (earlier
the same day, or at his previous game): he is trending toward playing, so he stays
tier A. Without a previous status (ESPN's string alone) DOUBTFUL is A2.

Nobody is benched *because* he is out or doubtful: a player leaves an active slot
only when a better-tier bench player with a game needs that slot, directly or
through a chain of shifts. With no such bench player he stays.

A bench player may take an active slot only when the slot is empty or its holder
is in a strictly worse tier — never a lateral swap, so this is not an optimizer.
Locked players (ESPN's lineupLocked or a started game) never move, and IR / the
unused slots 14-15 are never touched. Moves may chain through unlocked active
players who shift to another eligible active slot (a PG-only bench player can
take the PG slot if the current PG shifts to G and the G holder is the one who
sits); the shortest chain wins.

Every consumer of a plan (manual "Optimize today", the alert email, the auto
write) reads the same `Plan`, so "an issue exists" means exactly "a move exists".

`plan_ir` is the IR counterpart for the daily-actions view: it never runs inside
`plan_fill`, so nothing auto-applied ever touches slot 13. Where both are offered
(the Week desk's daily actions, Dime's get_lineup), IR wins over a start: an injured
player who sits today goes to IR while it has an open seat, because the roster spot
that frees for a pickup is worth more than the slim chance he plays, and the fill
plans on `ir_first`'s board so it doesn't also start him. With IR full he gets no IR
move, and the fill starts him over a player without a game, which costs nothing (he
may be cleared late). A player expected to play (`plays_today`) never goes to IR.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from typing import Collection, Iterable, Mapping, Optional, Sequence

# The slot ids and the out / IR sets are cv-core's (cv_core.espn_vocab), read by
# team insights and the overview too. DTD / GTD / QUESTIONABLE count as healthy here:
# ESPN still scores them if they play. A suspension is out but never opens IR (ESPN
# refuses it, TRAN_ROSTER_INELIGIBLE_IR_NOT_INJURED). DOUBTFUL is its own tier.
from utils.espn_helpers import (  # noqa: F401  (re-exported: providers.vocab and the readers import them here)
    ACTIVE_SLOT_IDS,
    BENCH_SLOT_ID,
    IR_SLOT_ID,
    IR_STATUSES,
    OUT_STATUSES,
)

UNTOUCHABLE_SLOT_IDS: frozenset[int] = frozenset({14, 15})
DOUBTFUL_STATUSES: frozenset[str] = frozenset({"DOUBTFUL"})

TIER_A, TIER_A2, TIER_B, TIER_C = 0, 1, 2, 3
MAX_CHAIN_HOPS = 4  # filler + up to three shifts + the evicted player


@dataclass(frozen=True)
class PlannerPlayer:
    player_id: int
    name: str
    slot_id: int
    eligible_slot_ids: frozenset[int]
    has_game: bool
    injury_status: Optional[str]
    locked: bool
    value: float = 0.0
    game_note: Optional[str] = None  # "vs LAL · 7:30 PM", supplied by the caller for move notes
    injured: bool = False            # ESPN's `injured` flag — its IR rule ("player is not injured")
    previous_status: Optional[str] = None  # the status before the current one; OUT -> DOUBTFUL is an upgrade

    @property
    def is_out(self) -> bool:
        return (self.injury_status or "ACTIVE").upper() in OUT_STATUSES

    @property
    def is_doubtful(self) -> bool:
        return (self.injury_status or "ACTIVE").upper() in DOUBTFUL_STATUSES

    @property
    def upgraded_doubtful(self) -> bool:
        """DOUBTFUL after being OUT: trending toward playing, so treated as healthy."""
        return self.is_doubtful and (self.previous_status or "").upper() in OUT_STATUSES

    @property
    def ir_eligible(self) -> bool:
        """ESPN lists slot 13 in every player's eligibleSlots and enforces "must be
        injured" only when the transaction lands (TRAN_ROSTER_INELIGIBLE_IR_NOT_INJURED),
        so IR eligibility is the injury flag, not the slot list. A suspension is not an
        injury: `is_out` would let it through, IR_STATUSES does not."""
        if IR_SLOT_ID not in self.eligible_slot_ids:
            return False
        return self.injured or (self.injury_status or "ACTIVE").upper() in IR_STATUSES

    @property
    def tier(self) -> int:
        if not self.has_game:
            return TIER_C
        if self.is_out:
            return TIER_B
        if self.is_doubtful and not self.upgraded_doubtful:
            return TIER_A2
        return TIER_A

    @property
    def playable(self) -> bool:
        """Has a game today and is neither OUT nor (un-upgraded) DOUBTFUL (tier A)."""
        return self.tier == TIER_A

    @property
    def bench_note(self) -> str:
        if not self.has_game:
            return "no game today"
        return (self.injury_status or "OUT").upper()


@dataclass(frozen=True)
class Move:
    player_id: int
    from_slot_id: int
    to_slot_id: int
    role: str = "shift"  # start | bench | shift
    note: Optional[str] = None


@dataclass(frozen=True)
class Unfilled:
    player_id: int
    name: str
    slot_id: int
    reason: str  # no_eligible_slot | slot_holder_locked


@dataclass(frozen=True)
class Plan:
    moves: tuple[Move, ...]
    unfilled: tuple[Unfilled, ...]
    summary: str

    @property
    def is_noop(self) -> bool:
        return not self.moves


@dataclass(frozen=True)
class MoveError:
    player_id: Optional[int]
    code: str
    message: str


# ------------------------------- helpers ------------------------------- #


def _active_capacity(slot_counts: Mapping[int, int]) -> dict[int, int]:
    return {s: int(slot_counts.get(s, 0) or 0) for s in ACTIVE_SLOT_IDS}


def roster_spots(slot_counts: Mapping[int, int]) -> int:
    """ESPN's roster limit: how many players may be off IR (every slot but IR).
    The bench itself is unbounded — its slot count only sizes the roster, and a
    starter can always be benched, leaving his spot empty."""
    return sum(int(v or 0) for k, v in slot_counts.items() if int(k) != IR_SLOT_ID)


def _off_ir(players: Sequence[PlannerPlayer]) -> int:
    return sum(1 for p in players if p.slot_id != IR_SLOT_ID)


def _occupants(players: Iterable[PlannerPlayer]) -> dict[int, list[PlannerPlayer]]:
    by_slot: dict[int, list[PlannerPlayer]] = {}
    for p in players:
        by_slot.setdefault(p.slot_id, []).append(p)
    return by_slot


def _by_id(players: Iterable[PlannerPlayer]) -> dict[int, PlannerPlayer]:
    return {p.player_id: p for p in players}


@dataclass(frozen=True)
class _Path:
    """filler -> slots[0]; shifters[i] slots[i] -> slots[i+1]; evicted (if any) slots[-1] -> BE."""
    slots: tuple[int, ...]
    shifters: tuple[PlannerPlayer, ...]
    evicted: Optional[PlannerPlayer]


def _find_path(filler: PlannerPlayer, board: Sequence[PlannerPlayer], capacity: Mapping[int, int], *,
               evictable: Optional[frozenset[int]] = None, allow_empty: bool = True) -> Optional[_Path]:
    """Shortest alternating path from the bench into an eligible slot.

    BFS over (slot, mover). A slot with spare capacity ends the path; a full slot
    ends it when one holder is unlocked and in a strictly worse tier than the
    filler (that holder sits); otherwise any unlocked holder may shift to another
    eligible active slot and the search continues. Among the shortest paths an
    empty slot beats an eviction, then the worst holder (tier C before B before
    A2, lowest value) is the one who sits.

    `evictable` limits who may sit to those ids, and `allow_empty=False` refuses a
    path that ends in a spare slot: `plan_reaction` uses both to find the chain
    that benches one player and nothing else.
    """
    occupants = _occupants(board)
    start_slots = sorted(s for s in filler.eligible_slot_ids if s in ACTIVE_SLOT_IDS and capacity.get(s, 0) > 0)
    if not start_slots:
        return None

    queue: deque[tuple[tuple[int, ...], tuple[PlannerPlayer, ...]]] = deque()
    visited_players = {filler.player_id}
    for s in start_slots:
        queue.append(((s,), ()))

    best: Optional[tuple[tuple[int, int, float, int], _Path]] = None
    best_depth: Optional[int] = None

    while queue:
        slots, shifters = queue.popleft()
        depth = len(slots)
        if best_depth is not None and depth > best_depth:
            break
        slot = slots[-1]
        holders = occupants.get(slot, [])
        if len(holders) < capacity.get(slot, 0):
            if allow_empty:
                candidate = ((0, 0, 0.0, slot), _Path(slots, shifters, None))
                if best is None or candidate[0] < best[0]:
                    best, best_depth = candidate, depth
            continue
        # BFS is depth-monotone: any candidate found here is at `best_depth` or is the first.
        shifting = {s.player_id for s in shifters}
        for holder in holders:
            if holder.locked or holder.player_id in shifting:
                continue
            if holder.tier > filler.tier and (evictable is None or holder.player_id in evictable):
                candidate = ((1, -holder.tier, holder.value, slot), _Path(slots, shifters, holder))
                if best is None or candidate[0] < best[0]:
                    best, best_depth = candidate, depth
        if best_depth is not None and depth >= best_depth:
            continue
        if depth >= MAX_CHAIN_HOPS:
            continue
        for holder in holders:
            if holder.locked or holder.player_id in visited_players:
                continue
            for nxt in sorted(holder.eligible_slot_ids):
                if nxt == slot or nxt not in ACTIVE_SLOT_IDS or capacity.get(nxt, 0) <= 0 or nxt in slots:
                    continue
                visited_players.add(holder.player_id)
                queue.append((slots + (nxt,), shifters + (holder,)))
    return best[1] if best else None


def _apply_path(filler: PlannerPlayer, path: _Path) -> list[Move]:
    moves = [Move(filler.player_id, BENCH_SLOT_ID, path.slots[0], role="start", note=filler.game_note)]
    for i, shifter in enumerate(path.shifters):
        moves.append(Move(shifter.player_id, path.slots[i], path.slots[i + 1], role="shift"))
    if path.evicted is not None:
        moves.append(Move(path.evicted.player_id, path.slots[-1], BENCH_SLOT_ID, role="bench", note=path.evicted.bench_note))
    return moves


def apply_moves(players: Sequence[PlannerPlayer], moves: Iterable[Move]) -> list[PlannerPlayer]:
    """The board after `moves`, applied simultaneously (swaps are pairs)."""
    target: dict[int, int] = {m.player_id: m.to_slot_id for m in moves}
    return [replace(p, slot_id=target[p.player_id]) if p.player_id in target else p for p in players]


def _unfilled_reason(filler: PlannerPlayer, board: Sequence[PlannerPlayer],
                     capacity: Mapping[int, int]) -> Optional[str]:
    """Why a bench player with a game stayed there — None when there is nothing to
    say (every active slot he could reach is held by someone at least as good)."""
    occupants = _occupants(board)
    locked_worse = False
    for s in filler.eligible_slot_ids:
        if s not in ACTIVE_SLOT_IDS or capacity.get(s, 0) <= 0:
            continue
        if any(h.locked and h.tier > filler.tier for h in occupants.get(s, [])):
            locked_worse = True
    if locked_worse:
        return "slot_holder_locked"
    if any(p.slot_id in ACTIVE_SLOT_IDS and p.tier > filler.tier for p in board):
        return "no_eligible_slot"  # a worse player starts in a slot this player cannot reach
    return None


# ------------------------------- public API ------------------------------- #


def _fillers(board: Iterable[PlannerPlayer]) -> list[PlannerPlayer]:
    """Bench players who may start, best first: plan_fill's order."""
    return sorted(
        (p for p in board if p.slot_id == BENCH_SLOT_ID and not p.locked and p.tier in (TIER_A, TIER_A2, TIER_B)),
        key=lambda p: (p.tier, -p.value, p.name),
    )


def plan_fill(players: Sequence[PlannerPlayer], slot_counts: Mapping[int, int]) -> Plan:
    capacity = _active_capacity(slot_counts)
    board = list(players)
    moves: list[Move] = []
    unfilled: list[Unfilled] = []

    fillers = _fillers(board)
    for filler in fillers:
        current = _by_id(board)[filler.player_id]
        if current.slot_id != BENCH_SLOT_ID:
            continue
        path = _find_path(current, board, capacity)
        if path is None:
            reason = _unfilled_reason(current, board, capacity) if current.tier == TIER_A else None
            if reason:
                unfilled.append(Unfilled(current.player_id, current.name, current.slot_id, reason))
            continue
        path_moves = _apply_path(current, path)
        moves.extend(path_moves)
        board = apply_moves(board, path_moves)

    return Plan(tuple(moves), tuple(unfilled), _summary(moves, unfilled, _by_id(players)))


def plan_reaction(players: Sequence[PlannerPlayer], slot_counts: Mapping[int, int], trigger_player_id: int) -> Plan:
    """The moves that answer one player's verdict change, and nothing else (the news
    plan's late-scratch pass). `players` carry the new verdict already.

    A starter now out or doubtful sits only when the whole board's fill would bench
    him, and then only for the first bench player, in plan_fill's order, who can
    take his slot directly or through shifts. A bench player now available starts
    when the fill would start him, by his own chain. Whatever else the board wants
    (an empty slot, an idle starter) belongs to the morning pass or the user, so a
    hand-set lineup is not re-planned by a news event. Empty = no reaction.
    """
    capacity = _active_capacity(slot_counts)
    board = list(players)
    trigger = _by_id(board).get(trigger_player_id)
    if trigger is None or trigger.locked:
        return Plan((), (), _summary((), (), {}))
    full = plan_fill(board, slot_counts).moves
    moves: list[Move] = []
    if trigger.slot_id in ACTIVE_SLOT_IDS:
        if any(m.player_id == trigger_player_id and m.to_slot_id == BENCH_SLOT_ID for m in full):
            only = frozenset({trigger_player_id})
            for filler in _fillers(board):
                if filler.tier >= trigger.tier:
                    break
                path = _find_path(filler, board, capacity, evictable=only, allow_empty=False)
                if path is not None and path.evicted is not None:
                    moves = _apply_path(filler, path)
                    break
    elif trigger.slot_id == BENCH_SLOT_ID:
        if any(m.player_id == trigger_player_id and m.from_slot_id == BENCH_SLOT_ID for m in full):
            path = _find_path(trigger, board, capacity)
            if path is not None:
                moves = _apply_path(trigger, path)
    return Plan(tuple(moves), (), _summary(moves, (), _by_id(players)))


def _summary(moves: Sequence[Move], unfilled: Sequence[Unfilled], names: Mapping[int, PlannerPlayer]) -> str:
    if not moves:
        return "Nothing to fill: every bench player with a game is blocked or the lineup is already set."
    starts = [m for m in moves if m.role == "start"]
    benches = [m for m in moves if m.role == "bench"]
    parts = [f"start {names[m.player_id].name}" for m in starts]
    parts += [f"bench {names[m.player_id].name} ({m.note})" for m in benches]
    text = f"{len(moves)} move(s): " + ", ".join(parts)
    if unfilled:
        text += f"; {len(unfilled)} still on the bench"
    return text


@dataclass(frozen=True)
class IrAction:
    kind: str                     # ir_in (slots 0-12 -> IR) | ir_out (IR -> bench / an open active slot)
    player_id: int
    move: Optional[Move]          # None when the roster has no seat for the returning player
    blocked_reason: Optional[str] = None   # roster_full


def plays_today(players: Iterable[PlannerPlayer]) -> frozenset[int]:
    """Who the fill counts on today: a game and tier A (healthy, questionable or day-to-day, an
    upgraded doubtful). Pass the board the fill reads (our verdicts in it) so a player we have
    cleared before ESPN does counts."""
    return frozenset(p.player_id for p in players if p.has_game and p.tier == TIER_A)


def plan_ir(players: Sequence[PlannerPlayer], slot_counts: Mapping[int, int], *,
            playing: Optional[Collection[int]] = None) -> tuple[IrAction, ...]:
    """IR housekeeping, every action judged against the CURRENT board so each one can be
    staged on its own: healthy players leave IR while the roster has a spot for them —
    into an eligible open active slot when there is one, else the (unbounded) bench —
    otherwise they are reported as blocked; injured players on slots 0-12 who sit today
    take the open IR seats, active-slot holders first, then the lowest value. One expected
    to play today (`playing`, by default `plays_today` of this board) stays off IR: the
    fill starts him. Locked players never move, and an ir_out here does not free a seat
    for an ir_in in the same pass — the next read does."""
    plays = plays_today(players) if playing is None else frozenset(playing)
    occupants = _occupants(players)
    capacity = _active_capacity(slot_counts)
    room = roster_spots(slot_counts) - _off_ir(players)
    ir_open = int(slot_counts.get(IR_SLOT_ID, 0) or 0) - len(occupants.get(IR_SLOT_ID, []))
    out: list[IrAction] = []

    returning = sorted((p for p in occupants.get(IR_SLOT_ID, []) if not p.locked and not p.ir_eligible),
                       key=lambda p: (-p.value, p.name))
    for p in returning:
        if room <= 0:
            out.append(IrAction("ir_out", p.player_id, None, "roster_full"))
            continue
        room -= 1
        open_slot = next((s for s in sorted(p.eligible_slot_ids)
                          if s in ACTIVE_SLOT_IDS and len(occupants.get(s, [])) < capacity.get(s, 0)), None)
        to = open_slot if open_slot is not None else BENCH_SLOT_ID
        out.append(IrAction("ir_out", p.player_id, Move(p.player_id, IR_SLOT_ID, to, role="shift", note="healthy")))
        occupants.setdefault(to, []).append(p)

    injured = sorted(
        (p for p in players
         if (p.slot_id in ACTIVE_SLOT_IDS or p.slot_id == BENCH_SLOT_ID) and not p.locked and p.ir_eligible
         and p.player_id not in plays),
        key=lambda p: (0 if p.slot_id in ACTIVE_SLOT_IDS else 1, p.value, p.name),
    )
    for p in injured[:max(ir_open, 0)]:
        out.append(IrAction("ir_in", p.player_id,
                            Move(p.player_id, p.slot_id, IR_SLOT_ID, role="shift", note=(p.injury_status or "OUT").upper())))
    return tuple(out)


def ir_first(players: Sequence[PlannerPlayer], ir: Sequence[IrAction]) -> list[PlannerPlayer]:
    """The board the fill plans on beside `plan_ir`'s actions: a bench player headed to IR is on
    IR already, so the fill never starts him (IR wins while it has an open seat). A starter headed
    there stays in his slot: a start that benches him and his IR move both take him out of it, and
    each row still stages on its own against the current board."""
    bound = {a.player_id for a in ir if a.kind == "ir_in" and a.move is not None}
    return [replace(p, slot_id=IR_SLOT_ID) if p.player_id in bound and p.slot_id == BENCH_SLOT_ID else p
            for p in players]


def _slot_label(slot_id: int) -> str:
    from utils.espn_helpers import POSITION_MAP  # a plain dict; the planner stays I/O-free
    label = POSITION_MAP.get(slot_id)
    return label if isinstance(label, str) and label else str(slot_id)


def _ineligible_message(player: PlannerPlayer, to_slot_id: int) -> str:
    """Why a move is refused before it reaches ESPN. Eligibility is ESPN's own list
    (`eligibleSlots`); IR appears on it only for players ESPN has marked OUT."""
    if to_slot_id == IR_SLOT_ID:
        return f"{player.name} can't go on IR — ESPN only allows players it lists as injured (OUT) there"
    eligible = [_slot_label(s) for s in sorted(player.eligible_slot_ids) if s in ACTIVE_SLOT_IDS]
    where = f" (eligible: {', '.join(eligible)})" if eligible else ""
    return f"{player.name} isn't eligible at {_slot_label(to_slot_id)}{where}"


def move_error(player: PlannerPlayer, m: Move, at: Optional[int] = None) -> Optional[MoveError]:
    """Why `player` can't make the one move `m` from `at` (by default the slot he holds), whatever
    else the send holds; None when he can."""
    if m.from_slot_id == m.to_slot_id:
        return MoveError(m.player_id, "SAME_SLOT", f"{player.name} is already in that slot")
    if m.from_slot_id in UNTOUCHABLE_SLOT_IDS or m.to_slot_id in UNTOUCHABLE_SLOT_IDS:
        return MoveError(m.player_id, "UNTOUCHABLE_SLOT", "That slot cannot be edited")
    if m.from_slot_id != (player.slot_id if at is None else at):
        return MoveError(m.player_id, "STALE_SLOT", f"{player.name} is no longer in that slot — refresh the lineup")
    if player.locked:
        return MoveError(m.player_id, "LOCKED", f"{player.name} is locked (game started)")
    eligible = (player.ir_eligible if m.to_slot_id == IR_SLOT_ID
                else m.to_slot_id == BENCH_SLOT_ID or m.to_slot_id in player.eligible_slot_ids)
    if not eligible:
        return MoveError(m.player_id, "INELIGIBLE", _ineligible_message(player, m.to_slot_id))
    return None


def validate_moves(players: Sequence[PlannerPlayer], slot_counts: Mapping[int, int],
                   moves: Sequence[Move]) -> list[MoveError]:
    """Why a user-submitted set of moves cannot be sent as one ESPN transaction (empty = fine)."""
    errors: list[MoveError] = []
    by_id = _by_id(players)
    seen: set[int] = set()
    for m in moves:
        if m.player_id in seen:
            errors.append(MoveError(m.player_id, "DUPLICATE_PLAYER", "A player may appear in at most one move"))
            continue
        seen.add(m.player_id)
        player = by_id.get(m.player_id)
        if player is None:
            errors.append(MoveError(m.player_id, "UNKNOWN_PLAYER", "Player is not on this roster"))
            continue
        error = move_error(player, m)
        if error is not None:
            errors.append(error)
    if errors:
        return errors

    after = apply_moves(players, moves)
    occupancy = _occupants(after)
    for slot_id, holders in sorted(occupancy.items()):
        if slot_id in UNTOUCHABLE_SLOT_IDS or slot_id == BENCH_SLOT_ID:
            continue   # the bench is bounded only by the roster, checked below
        limit = int(slot_counts.get(slot_id, 0) or 0)
        if len(holders) > limit:
            errors.append(MoveError(None, "CAPACITY",
                                    f"Slot {slot_id} would hold {len(holders)} players (limit {limit})"))
    # Coming off IR needs a roster spot; a board already over the limit isn't this send's doing.
    spots, before_off, after_off = roster_spots(slot_counts), _off_ir(players), _off_ir(after)
    if after_off > before_off and after_off > spots:
        errors.append(MoveError(None, "ROSTER_FULL",
                                f"Your roster is full: {after_off} players off IR for {spots} spots — "
                                "drop someone or move a player to IR first"))
    return errors
