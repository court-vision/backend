"""
Reconcile a draft session with the ESPN draft room's INIT snapshot.

The Draft Tap extension relays live picks to the frontend, which records them
through the ordinary pick endpoint. INIT is the other half: the room's full
state on every connect, decoded here (never in the browser) and folded into the
session in one transaction. It is the backfill for a late join and the
reconciliation for a reconnect — so it is idempotent: picks the session already
holds are skipped, and picks that disagree with what is recorded are reported,
never overwritten.

The heavy lifting is reused from `draft_service`: player resolution, the
strongest-shared-identity duplicate rule, pick geometry, the slot/length
validators, and the response shaper. This service only decodes, classifies, and
inserts.

`RoomHeader`, `apply_header` and `fold_picks` are the parts that are not about
INIT at all — they are "what a room says about itself" and "fold these made
picks into this session". The completed-draft import
(`services/drafts/draft_import_service.py`) is the second caller: the two differ in
where the picks come from and what provenance they carry, never in how a pick
is classified, placed, or inserted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Iterable, Optional, Union

from peewee import IntegrityError

from cv_core.errors import BadRequestError, ConflictError
from cv_core.sports import get_sport
from db.base import db, db_operation
from db.models.drafts import DraftPick, DraftSession
from schemas.common import ApiStatus
from schemas.draft import (
    DraftInitSyncRequest,
    DraftInitSyncResp,
    DraftInitSyncResponse,
    DraftPickCreate,
    DraftSyncConflict,
)
from services.drafts.draft_service import (
    espn_league_id_of,
    DraftService,
    SIMULATED_PICK_SOURCES,
    check_length_holds_picks,
    check_slot_in_range,
    duplicate_pick_of,
    lock_room,
    matching_keeper,
    pick_for_slot,
    pick_placement,
    round_of,
    total_picks_of,
    _keepers_of,
    _room_resp,
)
from utils.espn_draft_init import (
    decode_init,
    draft_type_of,
    espn_front,
    made_picks,
    my_slot_of,
    pick_order_of,
    position_limits_of,
    rounds_of,
    sport_of_draft,
    strip_init_prefix,
)

# ESPN's draft-state code in INIT and STATE frames: 0 before, 1 during, 2 after, 3 paused.
ESPN_AFTER_DRAFT = 2


@dataclass(frozen=True)
class RoomHeader:
    espn_league_id: int
    espn_team_id: int
    draft_state: int
    draft_type: str
    pick_order: list[int]
    my_slot: Optional[int]
    rounds: Optional[int]
    espn_front: int


def derive_header(decoded: dict) -> RoomHeader:
    """The session-shaping facts an INIT carries: order, slot, length, type."""
    order = pick_order_of(decoded)
    league = decoded.get("league") or {}
    return RoomHeader(
        espn_league_id=int(decoded["leagueId"]),
        espn_team_id=int(decoded["teamId"]),
        draft_state=int(league.get("draftState", 0)),
        draft_type=draft_type_of(decoded),
        pick_order=order,
        my_slot=my_slot_of(decoded, order),
        rounds=rounds_of(decoded),
        espn_front=espn_front(decoded),
    )


def check_sport(decoded: dict, session: DraftSession) -> None:
    """A room holds one sport's draft. Player ids and league ids are each sport's own, so another's picks would
    be taken for players who were never drafted."""
    theirs, ours = sport_of_draft(decoded), get_sport(session.sport)
    if theirs is not None and theirs is not ours:
        raise ConflictError(
            "DRAFT_INIT_SPORT_MISMATCH",
            f"That ESPN room drafts {theirs.name.lower()}, and this one is for {ours.name.lower()}",
            data={"sport": theirs.key, "session_sport": ours.key},
        )


def header_warnings(header: RoomHeader, session) -> list[str]:
    """How a session that already has picks disagrees with the room's header.

    Reported, not applied: rewriting the header on a live session would re-derive
    every recorded pick's round and slot. The user fixes it with the ordinary
    PATCH.
    """
    warnings: list[str] = []
    order = [int(t) for t in (session.pick_order or [])]
    if header.pick_order and order and header.pick_order != order:
        warnings.append("pick order differs from the ESPN room — fix it in the room header")
    if header.my_slot is not None and session.my_slot is not None and header.my_slot != session.my_slot:
        warnings.append(f"slot: session says {session.my_slot}, ESPN says {header.my_slot}")
    if header.rounds and session.rounds and header.rounds != session.rounds:
        warnings.append(f"rounds: session has {session.rounds}, ESPN has {header.rounds}")
    if header.draft_type != session.draft_type:
        warnings.append(f"draft type: session is {session.draft_type}, ESPN is {header.draft_type}")
    return warnings


def classify_pick(
    existing: list,
    pick_number: int,
    espn_player_id: int,
    player_id: Optional[int],
    player_name: Optional[str],
) -> Union[str, DraftSyncConflict]:
    """`"insert"`, `"skip"`, or a conflict for one made INIT pick.

    - same number AND same player  -> skip (already recorded; a normal reconnect)
    - same number, a different player -> pick_number_taken
    - the player already sits elsewhere -> player_already_drafted (with held_at)
    """
    at_number = next((p for p in existing if p.overall_pick == pick_number), None)
    if at_number is not None:
        same = duplicate_pick_of([at_number], player_id, espn_player_id, player_name) is not None
        if same:
            return "skip"
        return DraftSyncConflict(
            pick_number=pick_number,
            espn_player_id=espn_player_id,
            reason="pick_number_taken",
            held_espn_player_id=at_number.espn_player_id,
            message=f"Pick {pick_number} is already a different player in this session",
        )
    held_at = duplicate_pick_of(existing, player_id, espn_player_id, player_name)
    if held_at is not None:
        return DraftSyncConflict(
            pick_number=pick_number,
            espn_player_id=espn_player_id,
            reason="player_already_drafted",
            held_at=held_at,
            message=f"That player is already recorded at pick {held_at}",
        )
    return "insert"


def fill_empty_seat(session: DraftSession, header: RoomHeader) -> list[str]:
    """Take your seat from the room when the session has none, however many picks are in.

    Nothing recorded hangs on an empty seat: a pick goes by its number, and a keeper of yours can't be
    recorded without a seat. So unlike the rest of the header this moves no pick. A seat that is set
    stays as it is, and `header_warnings` says when ESPN's is another. ESPN's number is a place in
    ESPN's own pick order, and the session's picks are seated by the session's: where the two orders
    differ the same number is another team's roster, so the seat stays empty.
    """
    if session.my_slot is not None or header.my_slot is None:
        return []
    order = [int(team) for team in (session.pick_order or [])]
    if order and order != header.pick_order:
        return [f"slot: ESPN says {header.my_slot} of {len(header.pick_order)}, but in another pick order than this session's"]
    session.my_slot = header.my_slot
    session.updated_at = datetime.utcnow()
    session.save(only=[DraftSession.my_slot, DraftSession.updated_at])
    return []


@dataclass(frozen=True)
class IncomingPick:
    """One made pick as a room reports it, whatever reported it."""

    pick_number: int
    espn_player_id: int
    espn_team_id: int
    is_keeper: bool = False
    bid_amount: Optional[float] = None


@dataclass
class FoldResult:
    inserted: int = 0
    skipped: int = 0
    conflicts: list[DraftSyncConflict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    keeper_additions: list[dict] = field(default_factory=list)


def apply_header(session: DraftSession, header: RoomHeader, existing: list) -> tuple[bool, list[str]]:
    """Write the room's shape onto an empty session, or report the disagreement.

    Only an empty session is rewritten: re-deriving the header underneath
    recorded picks would move every one of their rounds and slots. Of a session
    that has picks only an empty seat is filled (`fill_empty_seat`). `rounds` is
    the one field a league's room keeps — a session created from league
    settings already knows how long the draft is, and the lobby does not
    overrule it. A league-less room only assumed the standard count, so the
    lobby it joins says how long its draft is.
    """
    if existing:
        return False, fill_empty_seat(session, header) + header_warnings(header, session)

    touched = []
    if header.pick_order:
        session.pick_order = header.pick_order
        touched.append(DraftSession.pick_order)
    if header.my_slot is not None:
        session.my_slot = header.my_slot
        touched.append(DraftSession.my_slot)
    if header.rounds is not None and (session.rounds is None or session.league_id is None):
        session.rounds = header.rounds
        touched.append(DraftSession.rounds)
    if header.draft_type != session.draft_type:
        session.draft_type = header.draft_type
        touched.append(DraftSession.draft_type)
    if not touched:
        return False, []

    league_size = len(session.pick_order or []) or None
    check_slot_in_range(session.my_slot, league_size)
    check_length_holds_picks(total_picks_of(session), [])
    session.updated_at = datetime.utcnow()
    session.save(only=touched + [DraftSession.updated_at])
    return True, []


def fold_picks(
    session: DraftSession,
    incoming: Iterable[IncomingPick],
    existing: list,
    *,
    my_espn_team_id: Optional[int],
    default_source: str,
    league_size: Optional[int],
) -> FoldResult:
    """Fold made picks into a session, ascending, one savepoint each.

    Idempotent by construction: a pick the session already holds is skipped and
    one that disagrees is reported, never overwritten — which is what makes a
    reconnect, a backfill and a re-import the same operation run twice.

    `existing` is appended to as inserts land, so a pick classified later in the
    same run sees the ones before it. The nested transaction is a savepoint: a
    racing insert becomes a reported conflict instead of poisoning everything
    already folded.
    """
    result = FoldResult()
    existing_keepers = _keepers_of(session)

    for made in incoming:
        pn, espn_id = made.pick_number, made.espn_player_id
        player = DraftService._resolve_player(DraftPickCreate(espn_player_id=espn_id), session.sport)
        player_id = player.id if player is not None else None
        player_name = player.name if player is not None else None

        verdict = classify_pick(existing, pn, espn_id, player_id, player_name)
        if verdict == "skip":
            result.skipped += 1
            continue
        if isinstance(verdict, DraftSyncConflict):
            result.conflicts.append(verdict)
            continue

        by_me = made.espn_team_id == my_espn_team_id
        source = default_source
        addition = None
        if made.is_keeper:
            source, addition = DraftSyncService._keeper_source(
                pn, espn_id, by_me, session, league_size, existing_keepers,
                result.keeper_additions, result.warnings, default_source,
            )

        bid = None
        if session.draft_type == "auction":
            amount = made.bid_amount or 0
            bid = amount if amount > 0 else None

        pick_round, pick_slot = pick_placement(
            pn, league_size, session.draft_type, session.pick_order, made.espn_team_id
        )
        try:
            with db.atomic():
                pick = DraftPick.create(
                    session_id=session.id,
                    overall_pick=pn,
                    round=pick_round,
                    slot=pick_slot,
                    player_id=player_id,
                    espn_player_id=espn_id,
                    espn_team_id=made.espn_team_id,
                    player_name=player_name,
                    by_me=by_me,
                    source=source,
                    bid=bid,
                )
            existing.append(pick)
            result.inserted += 1
            # Only a keeper pick that actually landed earns its designation: a
            # rolled-back insert must not leave the session naming a keeper it
            # never recorded.
            if addition is not None:
                result.keeper_additions.append(addition)
        except IntegrityError as exc:
            err = DraftService._pick_conflict(exc, pn, player_name)
            reason = "player_already_drafted" if err.error_code == "DRAFT_PLAYER_ALREADY_DRAFTED" else "pick_number_taken"
            result.conflicts.append(
                DraftSyncConflict(pick_number=pn, espn_player_id=espn_id, reason=reason, message=err.message)
            )
    return result


class DraftSyncService:

    @staticmethod
    def _link_decision(session: DraftSession, header: RoomHeader) -> Optional[int]:
        """Which ESPN draft this room follows, and whether this INIT links it.

        A linked room accepts only its own draft; a live room from before
        linking existed falls back to its league's provider id. A mock room
        links to the first room it reconciles with (the client asks the user
        before posting) and is exclusive from then on: one active room per user
        per ESPN draft. An import room links to the draft it imported, for the
        same reason and by the same rule.

        Called twice on purpose — once before the transaction, so an INIT from
        the wrong room is refused without taking a lock, and once from the
        locked row, because a concurrent INIT can link the room in between and
        the second request must not relink it from what it read beforehand.
        """
        expected = session.espn_league_id
        if expected is None and session.kind == "live" and session.league_id is not None:
            expected = espn_league_id_of(session.league)
        if expected is not None and header.espn_league_id != expected:
            raise ConflictError(
                "DRAFT_INIT_LEAGUE_MISMATCH",
                f"That ESPN room is league {header.espn_league_id}, this session is league {expected}",
                data={"espn_league_id": header.espn_league_id, "session_league_id": expected},
            )
        if session.espn_league_id is None and session.kind in ("live", "mock", "import"):
            DraftService._check_room_free(session.user_id, session.sport, header.espn_league_id, exclude_id=session.id)
            return header.espn_league_id
        return None

    @staticmethod
    @db_operation("drafts.sync_init")
    def sync_init(session_id: int, req: DraftInitSyncRequest) -> DraftInitSyncResponse:
        # 1. Decode. A payload that does not consume exactly is a truncated or
        #    wrong-version frame, not our snapshot.
        try:
            decoded = decode_init(strip_init_prefix(req.payload))
        except Exception as exc:  # ValueError / EOFError / binascii.Error
            raise BadRequestError("DRAFT_INIT_INVALID", "That INIT frame could not be decoded") from exc
        if decoded.get("_bytes_consumed") != decoded.get("_bytes_total"):
            raise BadRequestError("DRAFT_INIT_INVALID", "That INIT frame did not decode cleanly")

        # 2. Load the session (with its league).
        session = DraftService._session_or_404(session_id)
        header = derive_header(decoded)
        check_sport(decoded, session)

        # 3. Which ESPN draft this room follows — decided here so a wrong room
        #    fails before anything takes a lock, and decided again below from
        #    the locked row, which is the answer that counts.
        DraftSyncService._link_decision(session, header)

        with db.atomic():
            # Everything this room is allowed to become is read off its own row,
            # so take the row before deciding. Two INITs can both read the same
            # unlinked room; without the lock the second would relink it —
            # header and all — to a different draft from state it read before
            # the first landed. The autopicker takes the same lock for the same
            # reason, which is what keeps a room from both following a draft and
            # holding simulated picks.
            lock_room(session_id)
            session = DraftService._session_or_404(session_id)
            link = DraftSyncService._link_decision(session, header)

            if link is not None and DraftPick.select().where(
                (DraftPick.session == session_id) & (DraftPick.source.in_(SIMULATED_PICK_SOURCES))
            ).exists():
                # A room CV has simulated into cannot then start following an
                # ESPN draft: the pick numbers are already spent, so every INIT
                # pick would come back a conflict. The mirror of the
                # autopicker's own refusal — a room follows a real draft or
                # plays a simulated one, never both.
                raise ConflictError(
                    "DRAFT_ROOM_IS_SIMULATED",
                    "This room holds simulated picks; open a fresh room to follow an ESPN draft",
                )

            existing = DraftService._picks_of(session_id, session.sport)

            # 4. Header: written only onto an empty session (nothing to re-derive),
            #    but for a seat nobody has set.
            header_applied, warnings = apply_header(session, header, existing)

            # 5. Fold in each made pick, ascending.
            league_size = len(session.pick_order or []) or None
            folded = fold_picks(
                session,
                (
                    IncomingPick(
                        pick_number=int(made["pickNumber"]),
                        espn_player_id=int(made["playerId"]),
                        espn_team_id=int(made["teamId"]),
                        is_keeper=bool(made.get("isKeeper")),
                        bid_amount=made.get("bidAmount"),
                    )
                    for made in made_picks(decoded)
                ),
                existing,
                my_espn_team_id=header.espn_team_id,
                default_source="espn_sync",
                league_size=league_size,
            )
            inserted, skipped = folded.inserted, folded.skipped
            conflicts = folded.conflicts
            warnings = warnings + folded.warnings
            keeper_additions = folded.keeper_additions

            # 6. Persist any new keeper designations, the link, and the stamps.
            model_fields = []
            if keeper_additions:
                session.keepers = (session.keepers or []) + keeper_additions
                model_fields.append(DraftSession.keepers)
            if link is not None:
                session.espn_league_id = link
                model_fields.append(DraftSession.espn_league_id)
            if inserted and session.started_at is None:
                session.started_at = datetime.utcnow()
                model_fields.append(DraftSession.started_at)
            # The room is over when its picks fill the draft, or when ESPN's
            # own state says so (2 = after the draft) — whichever comes first.
            if session.status == "active" and (
                DraftService._closes_draft(session, len(existing)) or header.draft_state == ESPN_AFTER_DRAFT
            ):
                model_fields += DraftService._complete(session)
            if model_fields:
                session.updated_at = datetime.utcnow()
                try:
                    session.save(only=model_fields + [DraftSession.updated_at])
                except IntegrityError as exc:
                    raise DraftService._link_conflict(exc) from exc

        picks = DraftService._picks_of(session_id, session.sport)
        data = DraftInitSyncResp(
            session=_room_resp(session, picks),
            espn_league_id=header.espn_league_id,
            espn_team_id=header.espn_team_id,
            draft_state=header.draft_state,
            draft_type=session.draft_type,
            made=len(made_picks(decoded)),
            inserted=inserted,
            skipped=skipped,
            conflicts=conflicts,
            warnings=warnings,
            espn_front=header.espn_front,
            header_applied=header_applied,
            position_limits=position_limits_of(decoded, get_sport(session.sport)),
        )
        return DraftInitSyncResponse(
            status=ApiStatus.SUCCESS,
            message=f"INIT reconciled: {inserted} inserted, {skipped} skipped",
            data=data,
        )

    @staticmethod
    def _keeper_source(
        pick_number: int,
        espn_id: int,
        by_me: bool,
        session,
        league_size: Optional[int],
        existing_keepers: list,
        pending_additions: list[dict],
        warnings: list[str],
        default_source: str = "espn_sync",
    ) -> tuple[str, Optional[dict]]:
        """Decide how a room's keeper is stored.

        Another seat's keeper is a spent pick the front must step over, recorded
        `source="keeper", by_me=False` — never repriced (see `plan_keeper_moves`).
        My own keeper needs a designation the session can price at its own pick,
        or it is downgraded to an ordinary synced pick with a warning.
        """
        if not by_me:
            return "keeper", None

        round_number = round_of(pick_number, league_size) if league_size else None
        priced = (
            pick_for_slot(round_number, session.my_slot, league_size, session.draft_type)
            if round_number
            else None
        )
        if priced != pick_number:
            warnings.append(
                f"your keeper at pick {pick_number} does not sit at your slot's pick — recorded as an ordinary pick"
            )
            return default_source, None

        probe = _probe(espn_player_id=espn_id)
        already = matching_keeper(existing_keepers, probe) is not None or any(
            k.get("espn_player_id") == espn_id for k in pending_additions
        )
        addition = None if already else {"espn_player_id": espn_id, "round": round_number}
        return "keeper", addition


def _probe(**kwargs):
    """A pick-shaped stand-in for `matching_keeper`, which compares identities."""
    defaults = {"player_id": None, "espn_player_id": None, "player_name": None}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)
