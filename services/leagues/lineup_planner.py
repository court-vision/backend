"""
The day's lineup planner: its shapes (`PlannerPlayer`, `Move`, `Plan`, `IrAction`) and the Week
desk's own check of a move (`validate_moves`). Pure: no I/O, no settings, no ORM.

The planner runs on the features service (`services.moves.day_plan`, the Rust port in the features repo's
`fantasy/src/day.rs`); "Facts in Python, processing in Rust" step 7c deleted the Python planner that
answered before. Its rules, as the port keeps them:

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

IR's plan is the counterpart for the daily-actions view: it never runs inside the
fill, so nothing auto-applied ever touches slot 13. Where both are offered
(the Week desk's daily actions, Dime's get_lineup), IR wins over a start: an injured
player who sits today goes to IR while it has an open seat, because the roster spot
that frees for a pickup is worth more than the slim chance he plays, and the fill
plans on a board where he is headed there, so it doesn't also start him. With IR full he gets no IR
move, and the fill starts him over a player without a game, which costs nothing (he
may be cleared late). A player expected to play today never goes to IR.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Mapping, Optional, Sequence

# The slot ids and the out / IR sets are cv-core's (cv_core.espn_vocab), read by
# team insights and the overview too. DTD / GTD / QUESTIONABLE count as healthy here:
# ESPN still scores them if they play. A suspension is out but never opens IR (ESPN
# refuses it, TRAN_ROSTER_INELIGIBLE_IR_NOT_INJURED). DOUBTFUL is its own tier.
from cv_core.espn_vocab import (  # noqa: F401  (re-exported: providers.vocab and the readers import them here)
    ACTIVE_SLOT_IDS,
    BENCH_SLOT_ID,
    IR_SLOT_ID,
    IR_STATUSES,
    OUT_STATUSES,
)
from cv_core.sports import NBA, Sport


def untouchable_slot_ids(sport: Sport) -> frozenset[int]:
    """The slots nobody is ever moved to or from: neither active, the bench nor IR."""
    return frozenset(s.id for s in sport.slots if s.kind == "other")


UNTOUCHABLE_SLOT_IDS: frozenset[int] = untouchable_slot_ids(NBA)
DOUBTFUL_STATUSES: frozenset[str] = frozenset({"DOUBTFUL"})

TIER_A, TIER_A2, TIER_B, TIER_C = 0, 1, 2, 3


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
    sport: Sport = NBA               # whose slot ids these are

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
        """ESPN lists IR's slot in every player's eligibleSlots and enforces "must be
        injured" only when the transaction lands (TRAN_ROSTER_INELIGIBLE_IR_NOT_INJURED),
        so IR eligibility is the injury flag, not the slot list. A suspension is not an
        injury: `is_out` would let it through, IR_STATUSES does not."""
        if self.sport.ir_slot_id not in self.eligible_slot_ids:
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


def roster_spots(slot_counts: Mapping[int, int], sport: Sport = NBA) -> int:
    """ESPN's roster limit: how many players may be off IR (every slot but IR).
    The bench itself is unbounded — its slot count only sizes the roster, and a
    starter can always be benched, leaving his spot empty."""
    return sum(int(v or 0) for k, v in slot_counts.items() if int(k) != sport.ir_slot_id)


def _off_ir(players: Sequence[PlannerPlayer]) -> int:
    return sum(1 for p in players if p.slot_id != p.sport.ir_slot_id)


def _occupants(players: Iterable[PlannerPlayer]) -> dict[int, list[PlannerPlayer]]:
    by_slot: dict[int, list[PlannerPlayer]] = {}
    for p in players:
        by_slot.setdefault(p.slot_id, []).append(p)
    return by_slot


def _by_id(players: Iterable[PlannerPlayer]) -> dict[int, PlannerPlayer]:
    return {p.player_id: p for p in players}


def apply_moves(players: Sequence[PlannerPlayer], moves: Iterable[Move]) -> list[PlannerPlayer]:
    """The board after `moves`, applied simultaneously (swaps are pairs)."""
    target: dict[int, int] = {m.player_id: m.to_slot_id for m in moves}
    return [replace(p, slot_id=target[p.player_id]) if p.player_id in target else p for p in players]


# ------------------------------- public API ------------------------------- #


@dataclass(frozen=True)
class IrAction:
    kind: str                     # ir_in (a slot or the bench -> IR) | ir_out (IR -> bench / an open active slot)
    player_id: int
    move: Optional[Move]          # None when the roster has no seat for the returning player
    blocked_reason: Optional[str] = None   # roster_full


def _slot_label(slot_id: int, sport: Sport) -> str:
    return sport.slot_names.get(slot_id) or str(slot_id)


def _ineligible_message(player: PlannerPlayer, to_slot_id: int) -> str:
    """Why a move is refused before it reaches ESPN. Eligibility is ESPN's own list
    (`eligibleSlots`); IR appears on it only for players ESPN has marked OUT."""
    sport = player.sport
    if to_slot_id == sport.ir_slot_id:
        return f"{player.name} can't go on IR — ESPN only allows players it lists as injured (OUT) there"
    eligible = [_slot_label(s, sport) for s in sorted(player.eligible_slot_ids) if s in sport.active_slot_ids]
    where = f" (eligible: {', '.join(eligible)})" if eligible else ""
    return f"{player.name} isn't eligible at {_slot_label(to_slot_id, sport)}{where}"


def move_error(player: PlannerPlayer, m: Move, at: Optional[int] = None) -> Optional[MoveError]:
    """Why `player` can't make the one move `m` from `at` (by default the slot he holds), whatever
    else the send holds; None when he can."""
    if m.from_slot_id == m.to_slot_id:
        return MoveError(m.player_id, "SAME_SLOT", f"{player.name} is already in that slot")
    sport = player.sport
    if {m.from_slot_id, m.to_slot_id} & untouchable_slot_ids(sport):
        return MoveError(m.player_id, "UNTOUCHABLE_SLOT", "That slot cannot be edited")
    if m.from_slot_id != (player.slot_id if at is None else at):
        return MoveError(m.player_id, "STALE_SLOT", f"{player.name} is no longer in that slot — refresh the lineup")
    if player.locked:
        return MoveError(m.player_id, "LOCKED", f"{player.name} is locked (game started)")
    eligible = (player.ir_eligible if m.to_slot_id == sport.ir_slot_id
                else m.to_slot_id == sport.bench_slot_id or m.to_slot_id in player.eligible_slot_ids)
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

    sport = players[0].sport if players else NBA
    after = apply_moves(players, moves)
    occupancy = _occupants(after)
    for slot_id, holders in sorted(occupancy.items()):
        if slot_id in untouchable_slot_ids(sport) or slot_id == sport.bench_slot_id:
            continue   # the bench is bounded only by the roster, checked below
        limit = int(slot_counts.get(slot_id, 0) or 0)
        if len(holders) > limit:
            errors.append(MoveError(None, "CAPACITY",
                                    f"Slot {slot_id} would hold {len(holders)} players (limit {limit})"))
    # Coming off IR needs a roster spot; a board already over the limit isn't this send's doing.
    spots, before_off, after_off = roster_spots(slot_counts, sport), _off_ir(players), _off_ir(after)
    if after_off > before_off and after_off > spots:
        errors.append(MoveError(None, "ROSTER_FULL",
                                f"Your roster is full: {after_off} players off IR for {spots} spots — "
                                "drop someone or move a player to IR first"))
    return errors
