"""
Draft Lab sessions and picks: the per-user state a draft room is made of.

A session is the header (which league, which slot, how many rounds, keepers)
and its picks are the record. The board itself is derived from them and never
stored: `DraftBoardService` reads them and asks the features service for it on
every read.

Everything the provider already told us is prefilled at create time from the
team's synced league: draft type, pick order, rounds, keeper allowance. Not
`my_slot`: a league's order can still change before its draft. A room that
follows an ESPN draft reads it from there when it connects
(`draft_sync_service`); in any other room the user says it.

A keeper is a pick spent before the draft starts. Recorded with `source:
keeper` at the pick its round costs, it leaves the board like any pick but
never counts as the draft front (`draft_front`), so whose-turn arithmetic steps
over it the way a real keeper draft skips a kept slot.

Errors are raised, not returned (`core.responses`' rule): a missing session or
player is a `NotFoundError`, a pick number already taken — or a player already
drafted — a `ConflictError`, and anything the session's own shape forbids a
`BadRequestError`.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Iterable, Mapping, Optional

from peewee import JOIN, IntegrityError

from core.settings import settings
from services.leagues.owned_teams import refuse_other_sports
from cv_core.errors import BadRequestError, ConflictError, NotFoundError
from db.base import db, db_operation
from db.models.drafts import DraftPick, DraftSession
from cv_core.db.models.leagues import League
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.players import Player
from cv_core.db.models.teams import Team
from cv_core.sports import NBA
from cv_core.transformers import normalize_name
from schemas.common import ApiStatus
from schemas.draft import (
    DraftKeeper,
    DraftPickCreate,
    DraftPickDeleteResponse,
    DraftSessionDeleteResponse,
    DraftPickResp,
    DraftPickResponse,
    DraftSessionCreate,
    DraftSessionListResponse,
    DraftSessionResp,
    DraftSessionResponse,
    DraftSessionUpdate,
)
from services.scoring.category_value import rankable_categories
from services.scoring.resolver import resolve_scoring_for_room, resolve_scoring_for_team

# Roster slots that are not drafted for: the injury slot is filled from the
# roster, never from the draft board.
NON_DRAFTABLE_SLOTS = frozenset({"IR", ""})

# Rounds a room drafts when nothing says otherwise: ESPN's standard roster of
# ten starters and a three-deep bench. A synced league whose roster shape is
# known overrides it; a league-less room gets it outright.
DEFAULT_ROUNDS = 13

# How far past the next pick we look for the caller's next turn. A round of a
# 30-team league is 30 picks; two rounds is a generous ceiling for a snake.
_MY_TURN_SEARCH_LIMIT = 200

# The partial unique index migration 0013 puts on (session_id, player_id). Its
# name in a driver error is how a racing duplicate player is told from a taken
# pick number, which has its own index.
PLAYER_UNIQUE_INDEX = "draft_picks_session_player_uq"


# ---- pure draft arithmetic -------------------------------------------------


def rounds_from_roster_slots(roster_slots: Optional[Mapping[str, int]]) -> Optional[int]:
    """Draftable roster spots — starters plus bench, IR excluded.

    ESPN publishes no round count; the number of roster spots a manager has to
    fill *is* the round count for a full draft.
    """
    if not roster_slots:
        return None
    total = 0
    for slot, count in roster_slots.items():
        if str(slot).upper() in NON_DRAFTABLE_SLOTS:
            continue
        try:
            total += max(0, int(count))
        except (TypeError, ValueError):
            continue
    return total or None


def slot_of(overall_pick: int, league_size: int, draft_type: str = "snake") -> Optional[int]:
    """The 1-based slot in `pick_order` that owns `overall_pick`.

    Snake drafts reverse on even rounds — pick 11 of a 10-team draft belongs to
    slot 10 again, not slot 1. Auction drafts have no pick order at all.
    """
    if draft_type != "snake" or league_size < 1 or overall_pick < 1:
        return None
    index = (overall_pick - 1) % league_size
    round_number = (overall_pick - 1) // league_size + 1
    return index + 1 if round_number % 2 == 1 else league_size - index


def round_of(overall_pick: int, league_size: int, draft_type: str = "snake") -> Optional[int]:
    if draft_type != "snake" or league_size < 1 or overall_pick < 1:
        return None
    return (overall_pick - 1) // league_size + 1


def next_unused_pick(used: Iterable[int]) -> int:
    """The lowest unused pick number, so an undo mid-draft is re-fillable.

    Taking `max + 1` instead would leave a hole where a corrected pick was
    removed, and the hole would silently shift every later pick's slot.
    """
    taken = {int(p) for p in used}
    overall = 1
    while overall in taken:
        overall += 1
    return overall


def next_pick_for_slot(
    from_pick: int,
    slot: Optional[int],
    league_size: Optional[int],
    draft_type: str = "snake",
    skip: Iterable[int] = (),
    last: Optional[int] = None,
) -> Optional[int]:
    """The first pick at or after `from_pick` that belongs to `slot`.

    `skip` holds picks already spent — a keeper's — which are not a turn on
    the clock however much they belong to the slot.

    `last` is the final pick of the draft, when its length is known. Without
    it the search runs on into rounds the draft does not have and reports a
    turn past the end: a finished 13-round draft would answer "your next pick
    is 54", in a round nobody plays.
    """
    if draft_type != "snake" or not slot or not league_size:
        return None
    spent = {int(p) for p in skip}
    ceiling = max(1, from_pick) + _MY_TURN_SEARCH_LIMIT
    if last is not None:
        ceiling = min(ceiling, last + 1)
    for overall in range(max(1, from_pick), ceiling):
        if overall not in spent and slot_of(overall, league_size, draft_type) == slot:
            return overall
    return None


def pick_for_slot(
    round_number: Optional[int],
    slot: Optional[int],
    league_size: Optional[int],
    draft_type: str = "snake",
) -> Optional[int]:
    """The overall pick `slot` makes in `round_number` — what a keeper costs."""
    if (
        draft_type != "snake"
        or not round_number or round_number < 1
        or not slot or not league_size or slot > league_size
    ):
        return None
    base = (round_number - 1) * league_size
    return base + (slot if round_number % 2 == 1 else league_size - slot + 1)


def draft_front(used: Iterable[int], keeper_picks: Iterable[int] = ()) -> int:
    """Where the draft is: one past the last pick actually made on the clock.

    Keeper picks are spent before the draft starts, so they neither move the
    front forward nor can the front land on one — it steps over them the way
    a real keeper draft skips a kept slot.
    """
    spent = {int(p) for p in keeper_picks}
    played = [int(p) for p in used if int(p) not in spent]
    front = (max(played) + 1) if played else 1
    while front in spent:
        front += 1
    return front


def total_picks_of(session: DraftSession) -> Optional[int]:
    """How many picks the draft holds, when both its size and length are known."""
    league_size = len(session.pick_order or [])
    if not league_size or not session.rounds:
        return None
    return league_size * session.rounds


def resolve_overall_pick(
    used: Iterable[int], requested: Optional[int], total_picks: Optional[int]
) -> int:
    """Which pick number a new pick takes, or why it cannot have one.

    Pure so the rule is testable without a database: the write path still
    relies on the unique (session_id, overall_pick) index to settle a race the
    `used` snapshot cannot see.
    """
    taken = {int(p) for p in used}
    overall = requested if requested is not None else next_unused_pick(taken)
    if overall in taken:
        raise ConflictError("DRAFT_PICK_ALREADY_EXISTS", f"Pick {overall} is already recorded")
    if total_picks is not None and overall > total_picks:
        raise BadRequestError(
            "DRAFT_PICK_OUT_OF_RANGE",
            f"Pick {overall} is past the end of a {total_picks}-pick draft",
        )
    return overall


def pick_geometry(
    overall_pick: int, league_size: Optional[int], draft_type: str
) -> tuple[Optional[int], Optional[int]]:
    """(round, slot) of a pick — both None without a pick order, or in an auction.

    Derived, never authored: a pick's round and slot follow from its number
    and the session header, so a header change re-derives them (see
    `DraftService.update_session`).
    """
    if not league_size:
        return None, None
    return (
        round_of(overall_pick, league_size, draft_type),
        slot_of(overall_pick, league_size, draft_type),
    )


def seat_of(espn_team_id: Optional[int], pick_order: Optional[Iterable]) -> Optional[int]:
    """The 1-based seat of an ESPN team in the pick order, when both are known."""
    if espn_team_id is None:
        return None
    for index, team in enumerate(pick_order or []):
        try:
            if int(team) == int(espn_team_id):
                return index + 1
        except (TypeError, ValueError):
            continue
    return None


def pick_placement(
    overall_pick: int,
    league_size: Optional[int],
    draft_type: str,
    pick_order: Optional[Iterable] = None,
    espn_team_id: Optional[int] = None,
) -> tuple[Optional[int], Optional[int]]:
    """Round and seat of a pick. The seat is the one ESPN attributed the pick
    to when that team is known (a traded pick, an auction), else the snake
    geometry's; the round is always the geometry's."""
    pick_round, pick_slot = pick_geometry(overall_pick, league_size, draft_type)
    seat = seat_of(espn_team_id, pick_order)
    return pick_round, (seat if seat is not None else pick_slot)


def check_slot_in_range(my_slot: Optional[int], league_size: Optional[int]) -> None:
    """A confirmed slot must be a seat the pick order actually has.

    Checked against the *resulting* session on every write, not just when the
    slot itself is in the request: shrinking the pick order under a confirmed
    slot would otherwise leave a seat whose turn can never come up.
    """
    if my_slot is not None and league_size and my_slot > league_size:
        raise BadRequestError(
            "DRAFT_SLOT_OUT_OF_RANGE", f"Slot {my_slot} is outside a {league_size}-team draft"
        )


def check_length_holds_picks(total_picks: Optional[int], used: Iterable[int]) -> None:
    """A draft cannot be resized shorter than the picks already recorded in it."""
    last = max((int(p) for p in used), default=0)
    if total_picks is not None and last > total_picks:
        raise BadRequestError(
            "DRAFT_SHORTER_THAN_PICKS",
            f"Pick {last} is already recorded; a {total_picks}-pick draft cannot hold it",
        )


def lock_room(session_id: int) -> None:
    """Take a room's row for the rest of the calling transaction.

    Two writers decide what a room is allowed to become from facts on this row —
    the autopicker refuses a room that follows an ESPN draft, and the INIT sync
    refuses one that holds simulated picks. Read without a lock, both would see
    the state before the other's write and both would proceed, leaving a room
    that is somehow both. Whoever takes the row first now decides, and the other
    asks again.

    Its own statement on its own table: `FOR UPDATE` cannot be applied to the
    nullable side of an outer join, and every full read of a session joins the
    league. The transaction holds the lock however it was taken.
    """
    DraftSession.select(DraftSession.id).where(DraftSession.id == session_id).for_update().first()


def league_pending(session) -> bool:
    """A live room with no team yet: it adopts the league the Draft Tap connects to."""
    return getattr(session, "kind", None) == "live" and getattr(session, "team_id", None) is None


def espn_league_id_of(league: Optional[League]) -> Optional[int]:
    """The ESPN draft a synced ESPN league maps to; None for Yahoo or unsynced."""
    if league is None or getattr(league, "provider", None) != "espn":
        return None
    try:
        return int(league.provider_league_id)
    except (TypeError, ValueError):
        return None


def clean_name(name: Optional[str]) -> Optional[str]:
    """A room's label: trimmed, and None when there is nothing left."""
    cleaned = (name or "").strip()
    return cleaned or None


# Picks Court Vision recorded itself, and may therefore unrecord. Everything
# else in a room that follows an ESPN draft is ESPN's record.
CV_OWNED_PICK_SOURCES = frozenset({"manual", "mock", "dime"})
# Picks a simulation made, never a real draft's: the autopicker's, and Dime's in the
# user's mock seat. A room holding any can't then follow or import an ESPN draft.
SIMULATED_PICK_SOURCES = ("mock", "dime")


def pick_is_undoable(session: DraftSession, pick: DraftPick) -> bool:
    """Whether this room is allowed to unrecord this pick.

    A room that follows an ESPN draft does not own the picks ESPN made. Deleting
    one here changes nothing on ESPN's side, so the room immediately starts
    lying about the draft it claims to follow -- and because `fold_picks` is
    idempotent, the very next INIT reconcile puts the pick straight back. An
    undo that silently un-undoes itself is worse than one that refuses.

    What Court Vision recorded itself stays undoable even in such a room: a
    hand-entered pick, which is the designed answer to a frame the tap missed
    and must be correctable, and the autopicker's own picks, which a room has to
    be able to clear before it can follow a real draft again.

    A room following nothing -- an unlinked mock, a manual room, or one the user
    has deliberately unlinked -- owns every pick in it.
    """
    if session.espn_league_id is None:
        return True
    return pick.source in CV_OWNED_PICK_SOURCES


def punt_options(session: DraftSession) -> list[str]:
    """The category keys this room can concede.

    Resolved exactly as the board resolves its scoring, team preview and the
    room's own `scoring_format` included: a points league viewed as 9-cat *is*
    showing categories, and so is a league-less room created as one, so punting
    them is meaningful. Empty for a points-scored room, which has nothing to punt.
    """
    scoring = (
        resolve_scoring_for_team(session.team_id, roto=True) if session.team_id is not None
        else resolve_scoring_for_room(
            session.league if session.league_id is not None else None, session.scoring_format
        )
    )
    if not scoring.is_categories:
        return []
    return [c.key for c in rankable_categories(scoring)]


def normalize_punts(
    punts: Iterable[str], allowed: Iterable[str]
) -> tuple[list[str], list[str]]:
    """(kept, unknown) — deduped and lower-cased, in the order given.

    Returns rather than raises: only the caller knows whether an unknown key is
    a 400 or something to ignore.
    """
    permitted = {str(k).strip().lower() for k in allowed}
    kept: list[str] = []
    unknown: list[str] = []
    for raw in punts or ():
        key = str(raw).strip().lower()
        if not key or key in kept or key in unknown:
            continue
        (kept if key in permitted else unknown).append(key)
    return kept, unknown


def league_prefill(league: Optional[League]) -> dict:
    """Draft-room defaults from a synced league: type, order, rounds, keepers.

    Rounds are the one field that always has an answer: the league's draftable
    roster spots when it has synced them, else `DEFAULT_ROUNDS`.
    """
    if league is None:
        return {"draft_type": "snake", "pick_order": [], "rounds": DEFAULT_ROUNDS, "keeper_count": None}

    settings = dict(getattr(league, "draft_settings", None) or {})
    raw_type = str(settings.get("type") or "").upper()
    order: list[int] = []
    for team_id in settings.get("pick_order") or []:
        try:
            order.append(int(team_id))
        except (TypeError, ValueError):
            continue
    keeper_count = settings.get("keeper_count")
    try:
        keeper_count = int(keeper_count) if keeper_count is not None else None
    except (TypeError, ValueError):
        keeper_count = None

    return {
        # ESPN's other types (OFFLINE, AUTOPICK) still draft in pick order.
        "draft_type": "auction" if raw_type == "AUCTION" else "snake",
        "pick_order": order,
        "rounds": rounds_from_roster_slots(getattr(league, "roster_slots", None)) or DEFAULT_ROUNDS,
        "keeper_count": keeper_count,
    }


# ---- player identity -------------------------------------------------------


def _normalize_name(name: Optional[str]) -> str:
    """The `nba.players.name_normalized` rule, so names compare the way lookups do."""
    return normalize_name(str(name)) if name else ""


def duplicate_pick_of(
    existing: Iterable,
    player_id: Optional[int],
    espn_player_id: Optional[int],
    player_name: Optional[str],
) -> Optional[int]:
    """The overall pick already holding this player, or None.

    Each existing pick is compared at the strongest identity the two share:
    NBA id when both have one, else ESPN id, else normalized name. That is
    what lets a pick recorded before the player reached `nba.players` (ESPN id
    or name only) still collide with the same player recorded after he did —
    while two resolved players who happen to share a name stay distinct.
    """
    name_key = _normalize_name(player_name)
    for pick in existing:
        if player_id is not None and pick.player_id is not None:
            same = pick.player_id == player_id
        elif espn_player_id is not None and pick.espn_player_id is not None:
            same = pick.espn_player_id == espn_player_id
        else:
            same = bool(name_key) and _normalize_name(pick.player_name) == name_key
        if same:
            return pick.overall_pick
    return None


def matching_keeper(keepers: Iterable, pick) -> Optional[object]:
    """The designated keeper a pick records, by the same identity rule as
    `duplicate_pick_of`: strongest id the two share."""
    for keeper in keepers:
        if keeper.player_id is not None and pick.player_id is not None:
            same = keeper.player_id == pick.player_id
        elif keeper.espn_player_id is not None and pick.espn_player_id is not None:
            same = keeper.espn_player_id == pick.espn_player_id
        else:
            name = _normalize_name(keeper.name)
            same = bool(name) and _normalize_name(pick.player_name) == name
        if same:
            return keeper
    return None


def plan_keeper_moves(keepers: Iterable, picks: Iterable) -> dict[int, int]:
    """`{current overall_pick: new overall_pick}` for recorded keeper picks.

    A keeper's pick number is derived from the session header, so an edit that
    changes the slot, the pick order, the draft type or the keeper's round
    moves it — and leaving the row where it was would make the response and the
    clock arithmetic disagree (the response prices the keeper afresh on every
    read). Rather than let that drift, the rows move with the header.

    Raised, not silently skipped: a recorded keeper the edit leaves unpriceable
    (its designation gone, its round cleared, the slot unset) has no home, and
    a target another pick already holds cannot be taken.
    """
    picks = list(picks)
    keepers = list(keepers)
    # Reprice only my own keepers. `_keepers_of` prices keepers at my slot, so a
    # keeper the header moves must be mine. Another seat's keeper — a
    # `source="keeper"` row synced from an ESPN INIT, recorded `by_me=False` with
    # no designation of mine — is left where the room put it; pricing it against
    # my slot would strand it. A keeper recorded the ordinary way is mine (it
    # carries a designation, and the keeper flow marks it `by_me`), so an
    # explicit `by_me=False` *and* no matching designation is the only "not mine".
    def _mine(pick) -> bool:
        return getattr(pick, "by_me", True) or matching_keeper(keepers, pick) is not None

    keeper_picks = [p for p in picks if p.source == "keeper" and _mine(p)]
    if not keeper_picks:
        return {}

    moves: dict[int, int] = {}
    for pick in keeper_picks:
        keeper = matching_keeper(keepers, pick)
        target = getattr(keeper, "overall_pick", None) if keeper is not None else None
        if target is None:
            raise BadRequestError(
                "DRAFT_KEEPER_PICK_UNPRICED",
                f"Pick {pick.overall_pick} is a keeper this change leaves without a pick number"
                " — undo it first, or keep a round and slot it can be priced from",
            )
        if target != pick.overall_pick:
            moves[pick.overall_pick] = target

    # A target is free only if nothing holds it, or the holder is itself moving.
    held = {p.overall_pick for p in picks} - set(moves)
    for current, target in moves.items():
        if target in held:
            raise BadRequestError(
                "DRAFT_KEEPER_PICK_CONFLICT",
                f"Keeper at pick {current} would move to {target}, which is already recorded",
            )
    return moves


def resolve_lagging_picks(picks: Iterable) -> int:
    """Fill in `player_id`, in memory, on picks whose player has since been synced.

    A pick may be recorded with only an ESPN id or a name — the lag
    `usr.draft_picks` was shaped to carry. Once `nba.players` has the player,
    every reader must count the pick as his: the board would otherwise offer
    him again (and leave him out of the caller's cap count) from the day he
    synced. Resolution is ESPN id first, then a normalized name that matches
    exactly one player. Nothing is written; returns how many picks resolved.
    """
    lagging = [
        p for p in picks
        if p.player_id is None and (p.espn_player_id is not None or _normalize_name(p.player_name))
    ]
    if not lagging:
        return 0
    espn_ids = {p.espn_player_id for p in lagging if p.espn_player_id is not None}
    names = {_normalize_name(p.player_name) for p in lagging} - {""}
    clauses = []
    if espn_ids:
        clauses.append(Player.espn_id.in_(list(espn_ids)))
    if names:
        # A name means a player in play: nba.players also holds retired namesakes (migration 0031)
        clauses.append(Player.name_normalized.in_(list(names)) & Player.in_play())
    where = clauses[0]
    for clause in clauses[1:]:
        where = where | clause

    by_espn: dict[int, int] = {}
    by_name: dict[str, set[int]] = {}
    for rec in Player.select(Player.id, Player.espn_id, Player.name_normalized).where(where):
        if rec.espn_id is not None:
            by_espn[rec.espn_id] = rec.id
        by_name.setdefault(rec.name_normalized, set()).add(rec.id)

    resolved = 0
    for pick in lagging:
        player_id = by_espn.get(pick.espn_player_id) if pick.espn_player_id is not None else None
        if player_id is None:
            candidates = by_name.get(_normalize_name(pick.player_name), set())
            player_id = next(iter(candidates)) if len(candidates) == 1 else None
        if player_id is not None:
            pick.player_id = player_id
            resolved += 1
    return resolved


# ---- response shaping ------------------------------------------------------


def _keepers_of(session: DraftSession) -> list[DraftKeeper]:
    """Keepers as stored, each stamped with the pick it consumes — once the
    session has a slot and a pick order, and the keeper a round to cost."""
    order = [t for t in (session.pick_order or []) if isinstance(t, (int, float))]
    league_size = len(order) or None
    keepers: list[DraftKeeper] = []
    for raw in session.keepers or []:
        if not isinstance(raw, dict):
            continue
        fields = {k: v for k, v in raw.items() if k != "overall_pick"}
        keepers.append(DraftKeeper(
            **fields,
            overall_pick=pick_for_slot(
                fields.get("round"), session.my_slot, league_size, session.draft_type
            ),
        ))
    return keepers


def _stored_keepers(keepers: Iterable[DraftKeeper]) -> list[dict]:
    """What a keeper row keeps: identity and round. Its pick is derived on read."""
    return [k.model_dump(exclude_none=True, exclude={"overall_pick"}) for k in keepers]


def positions_of(picks: Iterable[DraftPick]) -> dict[int, str]:
    """Each picked player's primary position, as ESPN's market last had it this season."""
    players = {p.player_id for p in picks if p.player_id is not None}
    if not players:
        return {}
    newest = (
        DraftMarket.select(DraftMarket.player, DraftMarket.default_position_id)
        .where(
            DraftMarket.player.in_(players) & (DraftMarket.season == settings.nba_season)
            & DraftMarket.default_position_id.is_null(False)
        )
        .distinct(DraftMarket.player)
        .order_by(DraftMarket.player, DraftMarket.as_of_date.desc())
    )
    named = {row.player_id: NBA.position(row.default_position_id) for row in newest}
    return {player_id: name for player_id, name in named.items() if name}


def _pick_resp(pick: DraftPick, positions: Mapping[int, str]) -> DraftPickResp:
    return DraftPickResp(
        overall_pick=pick.overall_pick,
        round=pick.round,
        slot=pick.slot,
        player_id=pick.player_id,
        espn_player_id=pick.espn_player_id,
        espn_team_id=pick.espn_team_id,
        player_name=pick.player_name,
        position=positions.get(pick.player_id) if pick.player_id is not None else None,
        by_me=bool(pick.by_me),
        source=pick.source,
        bid=float(pick.bid) if pick.bid is not None else None,
        created_at=pick.created_at,
    )


def _room_resp(session: DraftSession, picks: list[DraftPick]) -> DraftSessionResp:
    """The session with every pick it holds."""
    return _session_resp(
        session,
        used_picks=[p.overall_pick for p in picks],
        picks=picks,
        keeper_count=DraftService._keeper_count_of(session),
        keeper_picks=[p.overall_pick for p in picks if p.source == "keeper"],
    )


def _session_resp(
    session: DraftSession,
    used_picks: Iterable[int],
    picks: Optional[list[DraftPick]] = None,
    keeper_count: Optional[int] = None,
    keeper_picks: Iterable[int] = (),
) -> DraftSessionResp:
    used = sorted({int(p) for p in used_picks})
    spent = frozenset(int(p) for p in keeper_picks)
    order = [int(t) for t in (session.pick_order or []) if isinstance(t, (int, float))]
    league_size = len(order) or None
    next_overall = next_unused_pick(used)
    # Where the draft actually is, which is not where the next pick *number*
    # is: an undo mid-draft leaves a hole, and `next_overall` is that hole. My
    # turn is counted from the front, or a correction would say I am on the
    # clock two rounds ago. Keeper picks are spent before the draft starts and
    # never move the front — see `draft_front`.
    front = draft_front(used, spent)
    total_picks = (league_size * session.rounds) if (league_size and session.rounds) else None
    positions = positions_of(picks or [])
    my_next = next_pick_for_slot(
        front, session.my_slot, league_size, session.draft_type, skip=spent, last=total_picks
    )
    until = (
        my_next - front - sum(1 for k in spent if front <= k < my_next)
        if my_next is not None else None
    )

    return DraftSessionResp(
        id=session.id,
        team_id=session.team_id,
        league_id=session.league_id,
        kind=session.kind,
        status=session.status,
        name=session.name,
        espn_league_id=session.espn_league_id,
        league_pending=league_pending(session),
        draft_type=session.draft_type,
        pick_order=order,
        my_slot=session.my_slot,
        rounds=session.rounds,
        keepers=_keepers_of(session),
        punts=[str(k) for k in (session.punts or []) if isinstance(k, str)],
        scoring_format=session.scoring_format,
        league_size=league_size,
        keeper_count=keeper_count,
        total_picks=total_picks,
        pick_count=len(used),
        next_overall_pick=next_overall,
        my_next_pick=my_next,
        picks_until_my_turn=until,
        picks=[_pick_resp(p, positions) for p in (picks or [])],
        started_at=session.started_at,
        completed_at=session.completed_at,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


class DraftService:
    """CRUD over `usr.draft_sessions` and `usr.draft_picks`."""

    # ---- sessions ----------------------------------------------------------

    @staticmethod
    @db_operation("drafts.create")
    def create_session(user_id: int, req: DraftSessionCreate) -> DraftSessionResponse:
        league: Optional[League] = None
        team: Optional[Team] = None
        if req.team_id is not None:
            team = Team.get_or_none((Team.team_id == req.team_id) & (Team.user_id == user_id))
            if team is None:
                raise NotFoundError("TEAM_NOT_FOUND", "Team not found")
            refuse_other_sports(team)       # the board and the market are the NBA's, and so is an ESPN draft's number
            league = team.league if team.league_id is not None else None

        prefill = league_prefill(league)
        draft_type = req.draft_type or prefill["draft_type"]
        pick_order = list(req.pick_order) if req.pick_order is not None else prefill["pick_order"]
        rounds = req.rounds if req.rounds is not None else prefill["rounds"]

        check_slot_in_range(req.my_slot, len(pick_order) or None)

        # A live room follows exactly one ESPN draft. With a team it is that
        # team's league's draft, linked here. Without one it is league-pending:
        # it links to whichever ESPN draft the Draft Tap connects to and adopts
        # that league then (`DraftAdoptionService`) — for a league joined
        # minutes before the draft, with no time to add the team first. A mock
        # room links to whichever ESPN lobby it first reconciles with; a manual
        # room follows nothing.
        espn_league_id = None
        if req.kind == "live" and team is not None:
            espn_league_id = espn_league_id_of(league)
            if espn_league_id is None:
                raise BadRequestError(
                    "DRAFT_LIVE_NEEDS_ESPN_LEAGUE",
                    "A live room needs a team in a synced ESPN league; use a mock room to practise with these settings",
                )
            DraftService._check_room_free(user_id, espn_league_id)

        try:
            session = DraftSession.create(
                user_id=user_id,
                team_id=req.team_id,
                league_id=league.id if league is not None else None,
                kind=req.kind,
                name=clean_name(req.name),
                espn_league_id=espn_league_id,
                draft_type=draft_type,
                pick_order=pick_order,
                my_slot=req.my_slot,
                rounds=rounds,
                keepers=_stored_keepers(req.keepers),
                # Only ever set on a league-less room -- the schema rejects it
                # alongside a team, and the 0021 CHECK is the backstop.
                scoring_format=req.scoring_format,
            )
        except IntegrityError as exc:
            # Two live rooms for one league racing past the check above: the
            # partial unique index decides, and the answer is the same 409.
            raise DraftService._link_conflict(exc) from exc

        prefilled = league is not None and (req.pick_order is None or req.rounds is None)
        return DraftSessionResponse(
            status=ApiStatus.SUCCESS,
            message=(
                "Draft session created from your league settings" if prefilled
                else "Draft session created"
            ),
            data=_session_resp(session, used_picks=(), keeper_count=prefill["keeper_count"]),
        )

    @staticmethod
    @db_operation("drafts.list")
    def list_sessions(user_id: int) -> DraftSessionListResponse:
        sessions = list(
            DraftSession.select(DraftSession, League)
            .join(League, JOIN.LEFT_OUTER)
            .where(DraftSession.user == user_id)
            .order_by(DraftSession.created_at.desc(), DraftSession.id.desc())
        )
        if not sessions:
            return DraftSessionListResponse(
                status=ApiStatus.SUCCESS, message="No draft sessions yet", data=[]
            )

        by_session = DraftService._picks_by_session([s.id for s in sessions])
        data = [
            _session_resp(
                s,
                used_picks=[n for n, _ in by_session.get(s.id, ())],
                keeper_count=league_prefill(s.league if s.league_id is not None else None)["keeper_count"],
                keeper_picks=[n for n, source in by_session.get(s.id, ()) if source == "keeper"],
            )
            for s in sessions
        ]
        return DraftSessionListResponse(
            status=ApiStatus.SUCCESS,
            message=f"{len(data)} draft session{'s' if len(data) != 1 else ''} fetched",
            data=data,
        )

    @staticmethod
    @db_operation("drafts.get")
    def get_session(session_id: int) -> DraftSessionResponse:
        session = DraftService._session_or_404(session_id)
        picks = DraftService._picks_of(session_id)
        return DraftSessionResponse(
            status=ApiStatus.SUCCESS,
            message="Draft session fetched",
            data=_room_resp(session, picks),
        )

    @staticmethod
    @db_operation("drafts.update")
    def update_session(session_id: int, req: DraftSessionUpdate) -> DraftSessionResponse:
        session = DraftService._session_or_404(session_id)
        fields = req.model_fields_set
        # Only the columns actually touched are written, so a PATCH never
        # clobbers a field a concurrent request changed. `my_slot` and `rounds`
        # are nullable and an explicit null clears them; the rest are NOT NULL
        # columns, where a null means "leave it alone".
        touched = [DraftSession.updated_at]
        reshaped = False    # pick order or draft type changed: picks re-derive

        if "pick_order" in fields and req.pick_order is not None:
            session.pick_order = list(req.pick_order)
            touched.append(DraftSession.pick_order)
            reshaped = True
        if "my_slot" in fields:
            session.my_slot = req.my_slot
            touched.append(DraftSession.my_slot)
        if "draft_type" in fields and req.draft_type is not None:
            session.draft_type = req.draft_type
            touched.append(DraftSession.draft_type)
            reshaped = True
        if "rounds" in fields:
            session.rounds = req.rounds
            touched.append(DraftSession.rounds)
        if "keepers" in fields and req.keepers is not None:
            session.keepers = _stored_keepers(req.keepers)
            touched.append(DraftSession.keepers)
        if "name" in fields:
            session.name = clean_name(req.name)
            touched.append(DraftSession.name)
        if "espn_league_id" in fields:
            # Linking is explicit and exclusive; an explicit null unlinks. Only
            # an ACTIVE room holds a draft, so a PATCH that also closes the room
            # is checked against the status it will have, not the one it had.
            resulting_status = req.status if ("status" in fields and req.status is not None) else session.status
            if req.espn_league_id is not None and resulting_status == "active":
                DraftService._check_room_free(session.user_id, req.espn_league_id, exclude_id=session.id)
            session.espn_league_id = req.espn_league_id
            touched.append(DraftSession.espn_league_id)
        if "punts" in fields and req.punts is not None:
            # Validated before anything is written: a punt the league does not
            # have would weigh nothing and quietly mislead the room into
            # thinking a build was set. An empty list clears the build.
            session.punts = DraftService._validated_punts(session, req.punts)
            touched.append(DraftSession.punts)
        if "status" in fields and req.status is not None:
            session.status = req.status
            touched.append(DraftSession.status)
            # A draft is only finished once; re-completing keeps the first time.
            if req.status == "completed" and session.completed_at is None:
                session.completed_at = datetime.utcnow()
                touched.append(DraftSession.completed_at)

        with db.atomic():
            picks = DraftService._picks_of(session_id)
            # It is the resulting session that has to hold together, whichever
            # fields the request carried: a pick order shrunk under a confirmed
            # slot, or a draft resized shorter than the picks already in it,
            # would leave a room whose own numbers disagree.
            league_size = len(session.pick_order or []) or None
            check_slot_in_range(session.my_slot, league_size)
            check_length_holds_picks(total_picks_of(session), (p.overall_pick for p in picks))
            # A pick's round and slot are derived from its number, the pick
            # order and the draft type. When either of the latter changes, every
            # recorded pick is re-derived in the same transaction — otherwise a
            # snake turned auction would still show rounds, and a resized order
            # would credit picks to seats that no longer exist.
            # A recorded keeper sits at the pick its round costs, and that
            # number is derived from the header too — so an edit that reprices
            # it has to move the row, or the response and the clock disagree.
            moves = plan_keeper_moves(_keepers_of(session), picks)
            if moves:
                DraftService._move_picks(picks, moves)
            if reshaped or moves:
                # One UPDATE per pick rather than bulk_update: its single CASE
                # statement has no column to type NULLs against, and turning a
                # snake into an auction makes every value NULL. This runs once
                # per header change, over at most a draft's worth of rows.
                for pick in picks:
                    pick.round, pick.slot = pick_placement(
                        pick.overall_pick, league_size, session.draft_type, session.pick_order, pick.espn_team_id
                    )
                    pick.save(only=[DraftPick.round, DraftPick.slot])
            session.updated_at = datetime.utcnow()
            try:
                session.save(only=touched)
            except IntegrityError as exc:
                # Two rooms linking to the same draft at once: the partial
                # unique index decides where the read above could not.
                raise DraftService._link_conflict(exc) from exc

        return DraftSessionResponse(
            status=ApiStatus.SUCCESS,
            message="Draft session updated",
            data=_room_resp(session, picks),
        )

    @staticmethod
    @db_operation("drafts.delete")
    def delete_session(session_id: int) -> DraftSessionDeleteResponse:
        """The room and every pick in it. The picks cascade at the database, but
        deleting them here keeps the intent readable and the count honest."""
        session = DraftService._session_or_404(session_id)
        with db.atomic():
            DraftPick.delete().where(DraftPick.session == session_id).execute()
            session.delete_instance()
        return DraftSessionDeleteResponse(
            status=ApiStatus.SUCCESS, message=f"Draft room #{session_id} deleted", data=session_id
        )

    # ---- picks -------------------------------------------------------------

    @staticmethod
    @db_operation("drafts.add_pick")
    def add_pick(session_id: int, req: DraftPickCreate, *, server_source: Optional[str] = None) -> DraftPickResponse:
        """`server_source` is the provenance only the server may claim (`dime`: Dime made the
        pick in the user's mock seat, services/dime/draft.py); no route passes it."""
        session = DraftService._session_or_404(session_id)
        # No pick order means no seats: a guessed size would invent a round and
        # slot for every pick and bound the draft at a length nobody set.
        league_size = len(session.pick_order or []) or None

        with db.atomic():
            existing = list(
                DraftPick.select(
                    DraftPick.overall_pick, DraftPick.player, DraftPick.espn_player_id, DraftPick.player_name
                ).where(DraftPick.session == session_id)
            )
            overall = resolve_overall_pick(
                (p.overall_pick for p in existing), req.overall_pick, total_picks_of(session)
            )
            player = DraftService._resolve_player(req)
            player_id = player.id if player is not None else None
            espn_player_id = req.espn_player_id or (player.espn_id if player is not None else None)
            player_name = req.player_name or (player.name if player is not None else None)
            # One player, one pick. Recorded twice he would inflate pick_count
            # while the board, which collapses picks to a set of ids, could only
            # hide him once; a correction goes through undo, not a second entry.
            held_at = duplicate_pick_of(existing, player_id, espn_player_id, player_name)
            if held_at is not None:
                raise ConflictError(
                    "DRAFT_PLAYER_ALREADY_DRAFTED",
                    f"{player_name or 'That player'} is already recorded at pick {held_at}",
                )
            # `keeper` is not a free-form label: it takes the pick out of the
            # draft front, so an unchecked one would let a client mark any
            # future number pre-spent and skew every whose-turn answer after
            # it. It has to name a keeper this session designated, at the pick
            # that keeper's round actually costs.
            if req.source == "keeper":
                DraftService._check_keeper_pick(
                    session, overall, player_id, espn_player_id, player_name
                )
            pick_round, pick_slot = pick_placement(
                overall, league_size, session.draft_type, session.pick_order, req.espn_team_id
            )
            try:
                pick = DraftPick.create(
                    session_id=session_id,
                    overall_pick=overall,
                    round=pick_round,
                    slot=pick_slot,
                    player_id=player_id,
                    espn_player_id=espn_player_id,
                    espn_team_id=req.espn_team_id,
                    player_name=player_name,
                    by_me=req.by_me,
                    source=server_source or req.source,
                    bid=req.bid,
                )
            except IntegrityError as exc:
                # Two clicks landing together: the reads above are advisory,
                # the unique indexes are what decide — and which one fired
                # says whether the number or the player was taken.
                raise DraftService._pick_conflict(exc, overall, player_name) from exc
            # The first recorded pick is when the draft actually started; the
            # last one is when it finished. `existing` is the set before this
            # insert, so the count includes keepers, which spend numbers too.
            if session.started_at is None:
                session.started_at = datetime.utcnow()
            session.updated_at = datetime.utcnow()
            fields = [DraftSession.started_at, DraftSession.updated_at]
            if DraftService._closes_draft(session, len(existing) + 1):
                fields += DraftService._complete(session)
            session.save(only=fields)

        unresolved = player is None
        return DraftPickResponse(
            status=ApiStatus.SUCCESS,
            message=(
                f"Pick {overall} recorded (player not in nba.players yet)" if unresolved
                else f"Pick {overall} recorded"
            ),
            data=_pick_resp(pick, positions_of([pick])),
        )

    @staticmethod
    @db_operation("drafts.remove_pick")
    def remove_pick(
        session_id: int, overall_pick: int, undone_on_espn: Optional[int] = None, and_later: bool = False,
    ) -> DraftPickDeleteResponse:
        """`undone_on_espn`: the room is following an undo that happened in ESPN's draft room, of this
        player (his ESPN id), so ESPN's own pick goes too. Without it such a pick is refused
        (`pick_is_undoable`).

        He has to be named because the same undo can come again once the number has a new player: a
        reloaded room replays the whole draft, and a second tab may be behind the first. Then there is
        nothing left to undo, as with a pick that is already gone.

        `and_later` takes the draft back to where this pick was made: the picks after it go with it, all or none.
        Keepers stay, since they were spent before the draft began."""
        with db.atomic():
            # The autopicker may be writing: its picks are in before the room is read, or refused after
            lock_room(session_id)
            pick = DraftPick.get_or_none(
                (DraftPick.session == session_id) & (DraftPick.overall_pick == overall_pick)
            )
            if pick is None:
                raise NotFoundError("DRAFT_PICK_NOT_FOUND", f"Pick {overall_pick} is not recorded")
            session = DraftService._session_or_404(session_id)
            if undone_on_espn is not None:
                player = DraftService._resolve_player(DraftPickCreate(espn_player_id=undone_on_espn))
                his = duplicate_pick_of([pick], player.id if player else None, undone_on_espn, player.name if player else None)
                if his is None:
                    raise NotFoundError("DRAFT_PICK_NOT_FOUND", f"Pick {overall_pick} is another player's by now")
            gone = [pick]
            if and_later:
                gone.extend(DraftPick.select().where(
                    (DraftPick.session == session_id) & (DraftPick.overall_pick > overall_pick) & (DraftPick.source != "keeper")
                ))
            # The one ESPN itself took back needs no leave
            if not all(pick_is_undoable(session, p) for p in (gone if undone_on_espn is None else gone[1:])):
                raise BadRequestError(
                    "DRAFT_PICK_NOT_UNDOABLE",
                    "ESPN recorded this pick, so this room cannot unrecord it: the draft is ESPN's "
                    "and the next sync would restore it. Only the league's commissioner can undo a "
                    "pick in ESPN, and the room follows that when it happens.",
                )
            # Undoing a pick in a finished draft means the draft is not finished:
            # the room reopens, so the last pick can close it again. A reopened
            # room holds its draft again, and a newer room may have taken it in
            # the meantime — refused up front, before anything is deleted.
            total = total_picks_of(session)
            held = DraftPick.select().where(DraftPick.session == session_id).count()
            reopens = session.status == "completed" and bool(total) and held - len(gone) < total
            if reopens and session.espn_league_id is not None:
                DraftService._check_room_free(session.user_id, session.espn_league_id, exclude_id=session.id)
            DraftPick.delete().where(DraftPick.id.in_([p.id for p in gone])).execute()
            if reopens:
                session.status = "active"
                session.completed_at = None
                session.updated_at = datetime.utcnow()
                try:
                    session.save(only=[DraftSession.status, DraftSession.completed_at, DraftSession.updated_at])
                except IntegrityError as exc:
                    raise DraftService._link_conflict(exc) from exc
        later = " and every later one" if and_later else ""
        return DraftPickDeleteResponse(
            status=ApiStatus.SUCCESS, message=f"Pick {overall_pick}{later} undone", data=overall_pick
        )

    # ---- internals ---------------------------------------------------------

    @staticmethod
    def _linked_elsewhere(user_id: int, espn_league_id: int, exclude_id: Optional[int] = None) -> Optional[int]:
        """Another ACTIVE room of this user already following that ESPN draft, if any."""
        query = DraftSession.select(DraftSession.id).where(
            (DraftSession.user == user_id)
            & (DraftSession.espn_league_id == espn_league_id)
            & (DraftSession.status == "active")
        )
        if exclude_id is not None:
            query = query.where(DraftSession.id != exclude_id)
        row = query.first()
        return row.id if row is not None else None

    @staticmethod
    def _check_room_free(user_id: int, espn_league_id: int, exclude_id: Optional[int] = None) -> None:
        """One active room per ESPN draft: the refusal names the room that has it."""
        other = DraftService._linked_elsewhere(user_id, espn_league_id, exclude_id)
        if other is not None:
            raise ConflictError(
                "DRAFT_ROOM_ALREADY_LINKED",
                f"ESPN draft {espn_league_id} is already linked to draft room #{other}",
                data={"existing_session_id": other, "espn_league_id": espn_league_id},
            )

    @staticmethod
    def _link_conflict(exc: IntegrityError) -> Exception:
        if "draft_sessions_user_espn_league_active_uq" in str(exc):
            return ConflictError(
                "DRAFT_ROOM_ALREADY_LINKED", "Another active draft room already follows that ESPN draft"
            )
        return exc

    @staticmethod
    def _closes_draft(session: DraftSession, pick_count: int) -> bool:
        """True when `pick_count` recorded picks fill a draft whose length is known."""
        total = total_picks_of(session)
        return bool(total) and pick_count >= total and session.status == "active"

    @staticmethod
    def _complete(session: DraftSession) -> list:
        """Mark the session finished; returns the fields to save."""
        session.status = "completed"
        if session.completed_at is None:
            session.completed_at = datetime.utcnow()
        return [DraftSession.status, DraftSession.completed_at]

    @staticmethod
    def _validated_punts(session: DraftSession, punts: Iterable[str]) -> list[str]:
        """The requested punts, restricted to categories this room actually has."""
        options = punt_options(session)
        if not options:
            raise BadRequestError(
                "PUNTS_NEED_CATEGORIES",
                "This draft is scored by points; there are no categories to punt",
            )
        kept, unknown = normalize_punts(punts, options)
        if unknown:
            raise BadRequestError(
                "PUNTS_UNKNOWN_CATEGORY",
                f"Not a category in this league: {', '.join(unknown)}. "
                f"This league scores {', '.join(options)}",
            )
        return kept

    @staticmethod
    def _session_or_404(session_id: int) -> DraftSession:
        """Ownership was settled by `get_owned_session`; this reloads the row."""
        session = (
            DraftSession.select(DraftSession, League)
            .join(League, JOIN.LEFT_OUTER)
            .where(DraftSession.id == session_id)
            .first()
        )
        if session is None:
            raise NotFoundError("DRAFT_SESSION_NOT_FOUND", "Draft session not found")
        return session

    @staticmethod
    def _keeper_count_of(session: DraftSession) -> Optional[int]:
        league = session.league if session.league_id is not None else None
        return league_prefill(league)["keeper_count"]

    @staticmethod
    def _picks_of(session_id: int) -> list[DraftPick]:
        picks = list(
            DraftPick.select()
            .where(DraftPick.session == session_id)
            .order_by(DraftPick.overall_pick)
        )
        # A pick recorded before its player reached nba.players reports him
        # once he has, without waiting for anything to rewrite the row.
        resolve_lagging_picks(picks)
        return picks

    @staticmethod
    def _move_picks(picks: list[DraftPick], moves: dict[int, int]) -> None:
        """Renumber picks through a scratch range, so no intermediate write
        collides with the unique (session_id, overall_pick) index — two keepers
        swapping numbers would otherwise trip it halfway through."""
        moving = [(p, moves[p.overall_pick]) for p in picks if p.overall_pick in moves]
        scratch = max((p.overall_pick for p in picks), default=0) + 1000
        for offset, (pick, _target) in enumerate(moving):
            pick.overall_pick = scratch + offset
            pick.save(only=[DraftPick.overall_pick])
        for pick, target in moving:
            pick.overall_pick = target
            pick.save(only=[DraftPick.overall_pick])

    @staticmethod
    def _check_keeper_pick(
        session: DraftSession,
        overall: int,
        player_id: Optional[int],
        espn_player_id: Optional[int],
        player_name: Optional[str],
    ) -> None:
        """A `keeper` pick must be one this session designated, at its own number."""
        probe = SimpleNamespace(
            player_id=player_id, espn_player_id=espn_player_id, player_name=player_name
        )
        keeper = matching_keeper(_keepers_of(session), probe)
        if keeper is None:
            raise BadRequestError(
                "DRAFT_KEEPER_NOT_DESIGNATED",
                f"{player_name or 'That player'} is not one of this draft's keepers"
                " — designate the keeper first, or record an ordinary pick",
            )
        if keeper.overall_pick is None:
            raise BadRequestError(
                "DRAFT_KEEPER_UNPRICED",
                f"{player_name or 'That keeper'} has no pick number yet"
                " — it needs a round, and the session needs a slot and a pick order",
            )
        if overall != keeper.overall_pick:
            raise BadRequestError(
                "DRAFT_KEEPER_WRONG_PICK",
                f"That keeper costs pick {keeper.overall_pick}, not {overall}",
            )

    @staticmethod
    def _pick_conflict(exc: IntegrityError, overall: int, player_name: Optional[str]) -> ConflictError:
        """The 409 for whichever unique index a racing insert tripped."""
        if PLAYER_UNIQUE_INDEX in str(exc):
            return ConflictError(
                "DRAFT_PLAYER_ALREADY_DRAFTED",
                f"{player_name or 'That player'} is already recorded in this draft",
            )
        return ConflictError("DRAFT_PICK_ALREADY_EXISTS", f"Pick {overall} is already recorded")

    @staticmethod
    def _picks_by_session(session_ids: list[int]) -> dict[int, list[tuple[int, str]]]:
        """Session id -> [(overall_pick, source)]: enough to place the front."""
        if not session_ids:
            return {}
        by_session: dict[int, list[tuple[int, str]]] = {}
        rows = (
            DraftPick.select(DraftPick.session, DraftPick.overall_pick, DraftPick.source)
            .where(DraftPick.session.in_(session_ids))
        )
        for row in rows:
            by_session.setdefault(row.session_id, []).append((row.overall_pick, row.source))
        return by_session

    @staticmethod
    def _resolve_player(req: DraftPickCreate) -> Optional[Player]:
        """NBA id -> ESPN id -> normalized name, in that order.

        Only an NBA id we cannot find is an error: an ESPN id or a name the
        board has not resolved yet is exactly the lag `usr.draft_picks` was
        shaped to carry, so the pick is recorded provider-side either way.
        """
        if req.player_id is not None:
            player = Player.get_or_none(Player.id == req.player_id)
            if player is None:
                raise NotFoundError("PLAYER_NOT_FOUND", f"No NBA player {req.player_id}")
            return player
        if req.espn_player_id is not None:
            player = Player.get_or_none(Player.espn_id == req.espn_player_id)
            if player is not None:
                return player
        if req.player_name:
            return Player.find_by_name(req.player_name)
        return None
