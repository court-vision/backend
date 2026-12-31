"""
Add/drop transactions: read the board, check the request against it and ESPN's
player pool, send it through the private fantasy-writer, verify by re-reading,
and audit in usr.roster_moves as a `kind='transaction'` row.

One entry point, plus the scheduled-pickup executor, which reuses `_validate`
and `_write` (services.moves.scheduled_pickup_service):

    apply    POST /teams/{id}/roster/transactions    pick up and/or release one player

It reuses the lineup editor's gates and errors (the writes switch, the
provider, the board's `can_write`, the stale check) and mirrors its write
chain, so a client that handles lineup moves already handles everything here
— plus ROSTER_TRANSACTION_INVALID (422, `data.reason`) for a request the board
or the pool refuses before ESPN is asked. Roster capacity and acquisition
limits are deliberately NOT pre-checked: ESPN is the authority, and its
refusal arrives as ROSTER_WRITE_REJECTED carrying ESPN's own sentence.

After today's first tip-off a transaction is next-day business on ESPN: it
goes out now, and ESPN applies it to tomorrow's roster (an added player joins
tomorrow, a dropped one plays out today). So one sent then skips today's locks,
as the pickup executor's swap the day before does, and is checked against
tomorrow's board; the response still carries today's, which the move leaves as
it was, and `counts_from` names the day it counts from. Adds and drops alone
behave the same (James, 2026-10-23).
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Collection, Optional

from cv_core.nba_calendar import EASTERN
from cv_core.errors import AppError, ProviderAuthError
from utils.constants import PROVIDER_AUTH_MESSAGES
from cv_core.logging import get_logger
from core.settings import settings
from db.base import run_db
from schemas.common import ApiStatus, LeagueInfo
from schemas.lineup_editor import LineupPlayer, LineupState
from schemas.roster_transaction import (
    RosterTransactionData,
    RosterTransactionPlayer,
    RosterTransactionReq,
    RosterTransactionResp,
)
from services.moves import roster_protection
from services.leagues.espn_service import PoolEntry
from services.clients.fantasy_writer_client import (
    FantasyWriterAuthRejected,
    FantasyWriterRejected,
    FantasyWriterUnavailable,
)
from services.moves.lineup_editor_service import (
    RosterStale,
    RosterWriteBlocked,
    RosterWriteDisabled,
    RosterWriteRejected,
    RosterWriteUnavailable,
    RosterWriteUnknown,
    _audit_insert,
    _audit_taken,
    _audit_update,
    _roster_slots,
    attempt_key,
)
from services.leagues.lineup_read_service import LineupReadService  # noqa: F401  (tests stand in for its read here)
from services.measures.move_metrics import MOVE_SHOWN, UNREAD, recorded
from services.leagues.providers import get_provider_adapter, get_roster_writer, provider_name, unavailable_message  # noqa: TID251 an add or a drop, after every check
from services.leagues.write_readback import MAY_BE_MADE, after_no_answer, read_until_shown

log = get_logger("roster_transaction")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RosterTransactionInvalid(AppError):
    """The board or ESPN's pool refuses the request before it is sent. `data.reason` is
    one of: nothing_to_do, same_player, drop_not_on_roster, drop_locked,
    add_already_on_roster, add_not_found, add_on_waivers, add_not_available, add_locked,
    drop_is_lane_holder (an active stream lane holds its spot with that player),
    drop_protected (the user protected that player: services/moves/roster_protection.py),
    drop_is_scheduled (a pending scheduled pickup already drops that player — `apply` only:
    the pickup executor, which reuses `_validate` and `_write`, is the one making that drop)."""

    status_code = 422
    api_status = ApiStatus.VALIDATION_ERROR
    error_code = "ROSTER_TRANSACTION_INVALID"
    default_message = "That roster change is not possible"
    log_level = "info"


def _invalid(reason: str, message: str, player_id: Optional[int] = None) -> RosterTransactionInvalid:
    return RosterTransactionInvalid(message=message, data={"reason": reason, "player_id": player_id})


# ------------------------------- shapes ------------------------------- #


def _lane_holders(team_id: int) -> set[int]:
    """The players active stream lanes hold their spots with, whom the desk may not drop."""
    from db.models.stream_lanes import active_lane_holders
    return active_lane_holders(team_id)


def _scheduled_drop(team_id: int, player_id: int):
    """The team's pending scheduled pickup that drops this player (the soonest), or None: dropped
    now, he would be missing from the roster on that pickup's day."""
    from db.models.scheduled_pickups import ScheduledPickup as Row
    return (Row.select()
            .where((Row.team == team_id) & (Row.status == "pending") & (Row.drop_player_id == player_id))
            .order_by(Row.nba_date, Row.id)
            .first())


def _day_label(d: date) -> str:
    return f"{d:%a %b} {d.day}"


def next_day_period(state: LineupState, now: datetime) -> Optional[int]:
    """Tomorrow's ESPN day when a move sent at `now` may count from it, else None (today).
    ESPN takes a transaction made after the day's first tip-off as next-day business (the
    scheduled pickup executor's swap the day before relies on it). Right at the tip ESPN may
    still take it for today, so the day it counts from is read off ESPN's boards after the
    write (`apply`). None too on a day without games, before the tip, on the season's last
    day, which has no tomorrow, and when ESPN reports no last day: tomorrow's board can't
    then be read to check the move."""
    if not state.nba_date or not state.first_game_time_et or state.scoring_period_id is None:
        return None
    final = state.final_scoring_period_id
    if final is None or state.scoring_period_id >= final:
        return None
    tip = EASTERN.localize(datetime.combine(date.fromisoformat(state.nba_date),
                                            time.fromisoformat(state.first_game_time_et)))
    return state.scoring_period_id + 1 if now >= tip else None


def idempotency_key(team_id: int, state: LineupState, add: Optional[int], drop: Optional[int]) -> str:
    return attempt_key(team_id, "txn", state.scoring_period_id, state.roster_version, add or 0, drop or 0)


async def _dime_roster_follows(team_id: int, add: Optional[int], drop: Optional[int], later_day: bool) -> None:
    """The roster Dime's events are recorded for (usr.autopilot_rosters, migration 0075) follows a move
    ESPN took, once its audit row is settled. A move that lands on a later day (after today's first
    tip, or the executor's swap the day before) leaves it as it is: today's board still has the
    dropped player, who plays out today, and lacks the added one, whose news Dime couldn't act on
    today; the first read of the day it lands brings the roster up. Dime's cached read expires again
    first: a read made while the move was being checked may hold the board from before it. Never
    raises (`rosters.moved`)."""
    from services.dime import events as ai_events
    ai_events.forget_roster(team_id)
    if later_day or (add is None and drop is None):
        return
    from services.dime import rosters as ai_rosters
    await ai_rosters.moved(team_id, add, drop)


def _moves_json(add: Optional[int], drop: Optional[int], names: dict[int, str]) -> list[dict[str, Any]]:
    moves: list[dict[str, Any]] = []
    if add is not None:
        moves.append({"player_id": add, "action": "add", "name": names.get(add, str(add))})
    if drop is not None:
        moves.append({"player_id": drop, "action": "drop", "name": names.get(drop, str(drop))})
    return moves


def _player(player_id: int, name: str, team: str) -> RosterTransactionPlayer:
    return RosterTransactionPlayer(player_id=player_id, name=name, team=team)


# ------------------------------- service ------------------------------- #


class RosterTransactionService:

    @staticmethod
    async def apply(team, league_info: LeagueInfo, req: RosterTransactionReq, *,
                    source: str = "manual", before_send: Optional[Callable[[int], Awaitable[None]]] = None
                    ) -> RosterTransactionResp:
        """`source` is the audit row's: 'manual' for the route, 'autopilot' when Dime sends its own
        chip (services/dime/acting.py), through every check the route makes. `before_send` is `_write`'s."""
        if not settings.roster_writes_enabled:
            raise RosterWriteDisabled()
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).transactions:
            raise RosterWriteBlocked(message=unavailable_message("roster_changes", league_info.provider),
                                     data={"reason": "provider_not_supported"})

        slots = _roster_slots(team)
        state = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=slots)
        if not state.can_write:
            raise RosterWriteBlocked(data={"reason": state.write_blocked_reason})
        if state.roster_version != req.roster_version or state.scoring_period_id != req.expected_scoring_period_id:
            raise RosterStale(data={"lineup": state.model_dump(mode="json")})

        add, drop = req.add_player_id, req.drop_player_id
        # Past today's first tip a move (an add, the drop riding on it, or a drop alone) lands on
        # tomorrow's roster, so today's locks don't apply to it; ESPN's own answer still does
        # (right at the tip it may still take the move for today, and refuse a locked player itself).
        next_day = next_day_period(state, _now())
        roster = state
        if next_day is not None:
            # ...and is checked against tomorrow's roster, which already holds tonight's earlier
            # after-tip swaps (a player added an hour ago can be dropped again).
            try:
                roster = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=slots,
                                                   scoring_period_id=next_day)
            except Exception as exc:
                log.warning("roster_transaction_tomorrow_read_failed", team_id=team.team_id, error=str(exc))
        protected = await roster_protection.ids(team.team_id) if drop is not None else frozenset()
        holder, pool_entry = await RosterTransactionService._validate(league_info, state, add, drop,
                                                                      check_locks=next_day is None, roster=roster,
                                                                      protected=protected)
        if drop is not None and holder is not None and drop in await run_db("txn.lane_holder", _lane_holders,
                                                                            team.team_id):
            raise _invalid("drop_is_lane_holder", f"{holder.name} holds the spot a stream lane is streaming — "
                                                  "stop the lane to drop them", drop)
        if drop is not None and holder is not None:
            pickup = await run_db("txn.scheduled_drop", _scheduled_drop, team.team_id, drop)
            if pickup is not None:
                raise _invalid("drop_is_scheduled", f"{holder.name} is already being dropped for {pickup.add_name} "
                                                    f"on {_day_label(pickup.nba_date)} — cancel that pickup to "
                                                    "drop them now", drop)

        if req.proposal_id is not None:
            # An AI desk chip: the same move it shows, still proposed, before ESPN is asked
            from services.dime import proposals  # the proposals module checks moves with this one
            await proposals.for_send(req.proposal_id, team.user_id, team.team_id, kind=proposals.TRANSACTION,
                                     add=add, drop=drop)

        names = {p.player_id: p.name for p in [*state.players, *roster.players]}
        if pool_entry is not None:
            names[pool_entry.player_id] = pool_entry.name
        fresh, verified, audit_id = await RosterTransactionService._write(
            user_id=team.user_id, team_id=team.team_id, league_info=league_info, state=state,
            add=add, drop=drop, moves=_moves_json(add, drop, names), fallback_slot_counts=slots,
            source=source, before_send=before_send, verify_scoring_period_id=next_day,
        )
        if req.proposal_id is not None:
            from services.dime import proposals
            await proposals.mark_sent(req.proposal_id, audit_id=audit_id)

        today = date.fromisoformat(state.nba_date)
        counts_from = today
        if next_day is not None:
            # Tomorrow's board holds the move whichever day ESPN took it for, so today's, read
            # again (`fresh`, which the caller keeps), names the day: a move ESPN took right at the
            # tip for today shows on it (the add there, the drop gone), one for tomorrow (or an
            # unreadable board) does not. A player added tonight was never on today's, so dropping
            # him counts from tomorrow either way. Should ESPN's day turn under the write, `fresh`
            # is the new day's board, and the move counts from that day.
            try:
                fresh = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=slots)
            except Exception as exc:
                log.warning("roster_transaction_today_reread_failed", team_id=team.team_id, error=str(exc))
                fresh = state
            on_today = {p.player_id for p in fresh.players}
            if fresh.scoring_period_id != state.scoring_period_id:
                took_today = False
            elif add is not None:
                took_today = add in on_today
            else:
                took_today = any(p.player_id == drop for p in state.players) and drop not in on_today
            if not took_today:
                counts_from = today + timedelta(days=1)

        added = _player(add, pool_entry.name, pool_entry.pro_team) if add is not None and pool_entry is not None else None
        dropped = _player(drop, holder.name, holder.team) if drop is not None and holder is not None else None
        parts = [f"Added {added.name}"] if added else []
        parts += [f"Dropped {dropped.name}"] if dropped else []
        return RosterTransactionResp(
            status=ApiStatus.SUCCESS,
            message=", ".join(parts) + f" — sent to {provider_name(league_info.provider)}"
                    + (f", counts from {_day_label(counts_from)}" if counts_from > today else "")
                    + ("" if verified else ", not yet confirmed"),
            data=RosterTransactionData(lineup=fresh, added=added, dropped=dropped, verified=verified,
                                       audit_id=audit_id, scoring_period_id=fresh.scoring_period_id,
                                       counts_from=counts_from.isoformat()),
        )

    # ---- validation ----

    @staticmethod
    async def _validate(league_info: LeagueInfo, state: LineupState, add: Optional[int], drop: Optional[int],
                        *, for_future_day: bool = False, check_locks: bool = True,
                        roster: Optional[LineupState] = None, protected: Collection[int] = (),
                        ) -> tuple[Optional[LineupPlayer], Optional[PoolEntry]]:
        """The board's answer for the drop and ESPN's pool answer for the add — or the
        first reason the request cannot go. Only the add needs the pool lookup.

        `for_future_day` is the scheduling check: today's locks and a waiver period say
        nothing about a later day, so those three refusals are skipped and only the
        roster / pool facts (on the board, in the league, on another team) count.
        `check_locks=False` is the executor's attempt on the day before: ESPN takes a
        swap made after the day's first tip as next-day business, so today's locks are
        not consulted — ESPN's own answer is — while a waiver period still refuses.
        `roster` is the board whose roster the move is checked against when that is not
        `state`'s (tomorrow's, for an add after today's first tip); the pool stays today's.
        `protected` is the team's protected players (ESPN ids, `roster_protection.ids`): none is a drop."""
        skip_locks = for_future_day or not check_locks
        if add is None and drop is None:
            raise _invalid("nothing_to_do", "Choose a player to add or a player to drop")
        if add is not None and add == drop:
            raise _invalid("same_player", "The player to add and the player to drop are the same", add)

        on_board = {p.player_id: p for p in (roster or state).players}
        holder: Optional[LineupPlayer] = None
        if drop is not None:
            holder = on_board.get(drop)
            if holder is None:
                raise _invalid("drop_not_on_roster", "That player is not on your roster", drop)
            if drop in protected:
                raise _invalid(roster_protection.DROP_PROTECTED, roster_protection.refusal_words(holder.name), drop)
            if holder.locked and not skip_locks:
                raise _invalid("drop_locked", f"{holder.name} is locked for today and cannot be dropped", drop)

        pool_entry: Optional[PoolEntry] = None
        if add is not None:
            if add in on_board:
                raise _invalid("add_already_on_roster", f"{on_board[add].name} is already on your roster", add)
            label = provider_name(league_info.provider)
            entries = await get_provider_adapter(league_info.provider).player_pool_entries(
                league_info, [add], scoring_period_id=state.scoring_period_id
            )
            pool_entry = entries.get(add)
            if pool_entry is None:
                raise _invalid("add_not_found", f"{label} does not list that player in this league", add)
            if pool_entry.status == "WAIVERS" and not for_future_day:
                until = f" until {pool_entry.waivers_until.isoformat()}" if pool_entry.waivers_until else ""
                raise _invalid("add_on_waivers", f"{pool_entry.name} is on waivers{until} — place the claim on {label}", add)
            if pool_entry.status == "ONTEAM" or pool_entry.on_team_id:
                raise _invalid("add_not_available", f"{pool_entry.name} is on another team's roster", add)
            if pool_entry.roster_locked and not skip_locks:
                raise _invalid("add_locked", f"{pool_entry.name} is locked for today and cannot be added", add)
        return holder, pool_entry

    # ---- the write chain (mirrors LineupEditorService._write) ----

    @staticmethod
    async def _write(*, user_id: int, team_id: int, league_info: LeagueInfo, state: LineupState,
                     add: Optional[int], drop: Optional[int], moves: list[dict[str, Any]],
                     fallback_slot_counts, source: str = "manual",
                     before_send: Optional[Callable[[int], Awaitable[None]]] = None,
                     verify_scoring_period_id: Optional[int] = None) -> tuple[LineupState, bool, int]:
        """`source` is the audit row's: 'manual' for the route, 'scheduled' for the pickup executor,
        'autopilot' for a move Dime sent itself (a chip of its own, or a pickup it scheduled).
        `before_send(audit_id)` runs once the audit row exists, right before the writer is called
        (the pickup executor's last check); when it raises, nothing is sent and the audit row says so.
        `verify_scoring_period_id` is the day whose board the write is checked against (today's when
        None): the executor's swap the day before is next-day business on ESPN, so today's board
        still shows the player dropped and only day D's shows the swap.

        The roster lock is checked here, right before the writer: every add/drop Court Vision sends
        comes through this chain, so a protected drop never reaches ESPN whatever asked for it
        (`roster_protection.guard`, which also refuses when the protections can't be read). With a
        `before_send` it is checked again once that has run: protecting can't cancel a pickup an
        attempt already holds, so one protected while the send was being claimed is refused there."""
        if not state.nba_date or not state.scoring_period_id:
            raise RosterWriteBlocked(data={"reason": "no_scoring_period"})
        key = idempotency_key(team_id, state, add, drop)
        audit_id = await run_db("roster_txn.audit_insert", _audit_insert, user_id, team_id,
                                date.fromisoformat(state.nba_date), state.scoring_period_id, source,
                                moves, key, kind="transaction")
        drop_name = next((m["name"] for m in moves if m.get("action") == "drop"), None)
        try:
            await roster_protection.guard(team_id, drop, drop_name)
            if before_send is not None:
                await before_send(audit_id)
                # Again once the send is claimed: a protection stored while it was being claimed found
                # the pickup held (so it couldn't cancel it) and must still keep the drop from ESPN.
                await roster_protection.guard(team_id, drop, drop_name)
        except Exception as exc:
            await run_db("roster_txn.audit_update", _audit_update, audit_id, "failed", error=f"not_sent: {exc}")
            raise

        later_day = verify_scoring_period_id is not None and verify_scoring_period_id != state.scoring_period_id

        def read() -> Awaitable[LineupState]:
            return get_provider_adapter(league_info.provider).read_lineup(
                team_id, league_info, fallback_slot_counts=fallback_slot_counts,
                scoring_period_id=verify_scoring_period_id,
            )

        def shows(board: LineupState) -> bool:
            ids = {p.player_id for p in board.players}
            return (add is None or add in ids) and (drop is None or drop not in ids)

        try:
            with recorded(source=source, team_id=team_id, kind="transaction"):
                result = await get_roster_writer(league_info.provider).apply_transaction(league_info, state, add, drop, key)
        except FantasyWriterRejected as exc:
            await run_db("roster_txn.audit_update", _audit_update, audit_id, "rejected",
                         provider_status=exc.espn_status, error=exc.message)
            raise RosterWriteRejected(message=exc.message, data={"espn_status": exc.espn_status,
                                                                  "espn_error_code": exc.espn_error_code}) from exc
        except FantasyWriterAuthRejected as exc:
            await run_db("roster_txn.audit_update", _audit_update, audit_id, "failed",
                         provider_status=exc.espn_status, error="provider_auth_rejected")
            raise ProviderAuthError("espn", PROVIDER_AUTH_MESSAGES["espn"]) from exc
        except FantasyWriterUnavailable as exc:
            from services.dime import events as ai_events
            ai_events.forget_roster(team_id)    # ESPN may have made it all the same
            try:
                found = await after_no_answer(exc, read, shows)
            except asyncio.CancelledError:
                await run_db("roster_txn.audit_update", _audit_update, audit_id, "failed",
                             provider_status=exc.espn_status, error=MAY_BE_MADE)
                raise
            await run_db("roster_txn.audit_update", _audit_update, audit_id, "failed" if found.board is None else "applied",
                         provider_status=exc.espn_status, error=found.says)
            if found.board is None:
                raise (RosterWriteUnavailable() if found.known else RosterWriteUnknown()) from exc
            await _dime_roster_follows(team_id, add, drop, later_day)
            return found.board, True, audit_id

        # ESPN took it: Dime's cached read of the team expires at once (the roster its events are
        # recorded for follows once the audit row is settled, `_dime_roster_follows`)
        from services.dime import events as ai_events
        ai_events.forget_roster(team_id)

        try:
            await run_db("roster_txn.audit_taken", _audit_taken, audit_id, result.espn_status)
            # ESPN's reads can trail the write: read again a little later while it doesn't show yet.
            fresh, verified, reads = await read_until_shown(read, shows)
        except asyncio.CancelledError:
            # Cancelled while waiting for the transaction to show: ESPN took it, so settle the row
            # the same way before the cancellation goes on (same as the lineup chain).
            await run_db("roster_txn.audit_update", _audit_update, audit_id, "applied_unverified",
                         provider_status=result.espn_status, error="verify_read_cancelled")
            await _dime_roster_follows(team_id, add, drop, later_day)
            raise
        except Exception as exc:
            # ESPN took the transaction and only the read-back failed: settle the row as applied,
            # just unverified, and hand back the pre-write board (same as the lineup chain).
            await run_db("roster_txn.audit_update", _audit_update, audit_id, "applied_unverified",
                         provider_status=result.espn_status, error=f"verify_read_failed: {exc}")
            MOVE_SHOWN.refused(UNREAD, source=source, team=team_id, kind="transaction")
            log.warning("roster_transaction_unverified", team_id=team_id, add=add, drop=drop,
                        espn_status=result.espn_status, error=str(exc))
            await _dime_roster_follows(team_id, add, drop, later_day)
            return state, False, audit_id

        await run_db("roster_txn.audit_update", _audit_update, audit_id,
                     "applied" if verified else "applied_unverified", provider_status=result.espn_status)
        MOVE_SHOWN(verified, source=source, team=team_id, kind="transaction", why=f"not after {reads} reads")
        log.info("roster_transaction_applied", team_id=team_id, add=add, drop=drop, verified=verified,
                 reads=reads, espn_status=result.espn_status, idempotent_replay=result.idempotent_replay)
        await _dime_roster_follows(team_id, add, drop, later_day)
        return fresh, verified, audit_id
