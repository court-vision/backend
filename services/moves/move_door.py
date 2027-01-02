"""
The door every roster move goes through (Backboard row `next-infra-project`, step 4).

    sent = await move_door.send(SlotMoves(moves), by, state)            players into other slots
    sent = await move_door.send(Transaction(add, drop, names), by, state)    a player added, one dropped, or both
    sent = await move_door.send(Claim(add, drop, names), by, state)          a claim on a player on waivers
    sent = await move_door.send(ClaimBack(claim_id, add, drop, names), by, state)    that claim taken back

`send` notes the move in the log (usr.roster_moves), sends it through the private fantasy-writer, reads the roster back until
ESPN shows it (services/leagues/write_readback.py), and settles the log. It comes back once the move shows, or a few seconds later
without that (`shown` is false), and raises when ESPN didn't take it. Nobody else sends a move, waits for one or
writes down how it went, whoever asked: the desk, Dime, auto-lineup, daily actions, a scheduled pickup, a lane, a late scratch.
A claim moves nobody until ESPN has run it, hours later. It shows on the team's own list of claims
(services/leagues/espn_claims.py), and that it is made means that it is in, not that it is won.
(A lineup that would change nothing isn't sent; services/moves/lineup_editor_service.py notes it as a `noop`.)

The caller has checked the move against `state`, the board it was made from: a manager's own rules, the league's limits and the
locks are theirs to know (services/moves/lineup_editor_service.py, services/moves/roster_transaction_service.py). One check is made
here, right before ESPN: no drop of a player the user protects goes out, whatever asked for it.

Whatever is kept of the league ends with the move, by the row's own times (services/leagues/league_reader.py), and its flow is told to
look at the league again (services/leagues/league_open.py). Neither holds the move up.

A write that nobody heard back from may have been made. ESPN's roster is asked at once, and `settle_unanswered` asks again later
about the ones it couldn't tell.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, ClassVar, Iterator, Mapping, NamedTuple, Optional, Protocol, Sequence

from cv_core.errors import ConflictError, ProviderAuthError, ServiceUnavailableError
from cv_core.logging import get_logger
from cv_core.sports import sport_of
from db.base import run_db
from schemas.common import LeagueInfo
from schemas.lineup_editor import LineupState
from services.clients import fantasy_writer_client
from services.leagues import league_open
from services.leagues.espn_claims import Claims, PendingClaim
from services.moves import roster_protection
from services.measures import signup_steps
from services.clients.fantasy_writer_client import (
    FantasyWriterAuthRejected,
    FantasyWriterRejected,
    FantasyWriterUnavailable,
    WriterResult,
)
from services.leagues.lineup_planner import Move as SlotMove
from services.measures.move_metrics import MOVE_SHOWN, UNREAD, recorded
from services.leagues.providers import RosterWriter, get_provider_adapter, get_roster_writer  # noqa: TID251 the door itself
from services.leagues.write_readback import MAY_BE_MADE, after_no_answer, read_until_shown
from utils.constants import PROVIDER_AUTH_MESSAGES

log = get_logger("move_door")

# What a row's error says of a write that ESPN may have taken: it was being sent (the process died there), or it got no
# answer and the roster couldn't be read
IN_FLIGHT = "in_flight"
UNANSWERED = (IN_FLIGHT, MAY_BE_MADE)


# ------------------------------- why a move isn't made ------------------------------- #


class RosterWriteBlocked(ConflictError):
    error_code = "ROSTER_WRITE_BLOCKED"
    default_message = "This lineup cannot be changed from Court Vision"


class RosterWriteRejected(ConflictError):
    error_code = "ROSTER_WRITE_REJECTED"
    default_message = "ESPN rejected the lineup change"


class RosterWriteUnavailable(ServiceUnavailableError):
    error_code = "ROSTER_WRITE_UNAVAILABLE"
    default_message = fantasy_writer_client.UNAVAILABLE_MESSAGE


class RosterWriteUnknown(RosterWriteUnavailable):
    """The write went out and got no answer, and the board can't be read to see whether ESPN made it."""
    error_code = "ROSTER_WRITE_UNKNOWN"
    default_message = ("ESPN didn't answer, so we don't know yet whether the change went through. "
                       "Look at your roster in a minute before you send it again")


class RosterWritePartial(RosterWriteUnavailable):
    """A change that goes out in two parts: ESPN has the first, and couldn't be reached for the second. Its message says which
    is which, and the page shows it, where it puts words of its own in place of `RosterWriteUnavailable`'s."""
    error_code = "ROSTER_WRITE_PARTIAL"


# ------------------------------- a move ------------------------------- #


def attempt_key(*says: object) -> str:
    """A write's key at the writer, which answers a key it has seen from memory for ten minutes, without asking ESPN. So
    each attempt has its own: a move made again after ESPN refused it, or after it was undone, is a new one."""
    return ":".join([*map(str, says), secrets.token_hex(6)])


class Move[Board](Protocol):
    """One kind of move. `Board` is what ESPN shows it on."""

    kind: ClassVar[str]

    def logged(self) -> list[dict[str, Any]]:
        """Its log row's moves."""
        ...

    def key(self, team_id: int, state: LineupState) -> str: ...

    def write(self, writer: RosterWriter, league_info: LeagueInfo, state: LineupState, key: str) -> Awaitable[WriterResult]: ...

    def day(self, state: LineupState) -> Optional[int]:
        """The ESPN day it shows on; None: today, whichever that is by then."""
        ...

    def day_unanswered(self, state: LineupState) -> Optional[int]:
        """The day to look for one on that got no answer."""
        ...

    def read(self, by: By, state: LineupState, day: Optional[int]) -> Awaitable[Board]: ...

    def is_on(self, board: Board) -> bool: ...

    def made_unanswered(self, board: Board) -> bool:
        """Whether the board proves that one without an answer was made."""
        ...

    def unseen(self, board: Optional[Board], state: LineupState, result: WriterResult) -> Board:
        """The board to answer with when ESPN took the move and doesn't show it, or couldn't be read (None)."""
        ...

    async def allowed(self, team_id: int) -> None:
        """Raises when the move must not go out."""
        ...

    def taken(self, team_id: int) -> None:
        """ESPN has it, or may have."""
        ...

    async def settled(self, team_id: int, state: LineupState) -> None:
        """ESPN has it, and the log says so."""
        ...


class _ShownOnItsBoard[Board](ABC):
    """A move that its board shows, whether ESPN's answer came or not."""

    @abstractmethod
    def is_on(self, board: Board) -> bool: ...

    def made_unanswered(self, board: Board) -> bool:
        return self.is_on(board)


class _OnTheRoster(_ShownOnItsBoard[LineupState]):
    """A move that the roster's board shows."""

    def read(self, by: By, state: LineupState, day: Optional[int]) -> Awaitable[LineupState]:
        return get_provider_adapter(by.league_info.provider).read_lineup(
            by.team_id, by.league_info, fallback_slot_counts=by.roster_slots, scoring_period_id=day)

    def unseen(self, board: Optional[LineupState], state: LineupState, result: WriterResult) -> LineupState:
        return board if board is not None else state


@dataclass(frozen=True)
class SlotMoves(_OnTheRoster):
    """Players of one day's lineup into other slots."""

    kind: ClassVar[str] = "lineup"
    moves: Sequence[SlotMove]
    # Those of them that count from a later ESPN day than the board's, and that day (services/moves/next_day.py)
    later: Sequence[SlotMove] = ()
    later_day: Optional[int] = None

    def logged(self) -> list[dict[str, Any]]:
        return [{"player_id": m.player_id, "from_slot_id": m.from_slot_id, "to_slot_id": m.to_slot_id,
                 "role": m.role, "note": m.note} for m in self.moves]

    def _for_the_day(self) -> list[SlotMove]:
        """Those that count on the board's own day. Where there are any, they are what the send is looked for by: ESPN takes
        its moves whole or not at all, while the later day may have a lineup of its own, or the later ones from a send
        before this."""
        return [m for m in self.moves if m not in self.later]

    def key(self, team_id: int, state: LineupState) -> str:
        digest = hashlib.sha1(json.dumps(self.logged(), sort_keys=True).encode()).hexdigest()[:12]
        return attempt_key(team_id, state.scoring_period_id, state.roster_version, digest)

    def write(self, writer: RosterWriter, league_info: LeagueInfo, state: LineupState, key: str) -> Awaitable[WriterResult]:
        return writer.apply_lineup(league_info, state, list(self.moves), key)

    def day(self, state: LineupState) -> Optional[int]:
        if not self._for_the_day():
            return self.later_day
        return state.scoring_period_id if state.future else None

    def day_unanswered(self, state: LineupState) -> Optional[int]:
        # Today too is asked for by its number: once ESPN's day has turned that read is refused, while the plain one
        # would be the next day's lineup, which says nothing about this write
        return state.scoring_period_id if self._for_the_day() else self.later_day

    def is_on(self, board: LineupState) -> bool:
        """Whether that day's board has the send. Who comes off IR to the bench for a later day may be in a seat there: ESPN
        puts him into an open one he can play (services/moves/next_day.py)."""
        slots = {p.player_id: p.lineup_slot_id for p in board.players}
        if for_the_day := self._for_the_day():
            return all(slots.get(m.player_id) == m.to_slot_id for m in for_the_day)
        sport = sport_of(board)
        return all(slots.get(m.player_id) == m.to_slot_id
                   or (m.to_slot_id == sport.bench_slot_id and slots.get(m.player_id) not in (None, sport.ir_slot_id))
                   for m in self.moves)

    async def allowed(self, team_id: int) -> None:
        pass

    def taken(self, team_id: int) -> None:
        pass

    async def settled(self, team_id: int, state: LineupState) -> None:
        pass


def _add_and_drop(add: Optional[int], drop: Optional[int], names: Mapping[int, str]) -> list[dict[str, Any]]:
    return [{"player_id": player, "action": action, "name": names.get(player, str(player))}
            for player, action in ((add, "add"), (drop, "drop")) if player is not None]


@dataclass(frozen=True)
class Transaction(_OnTheRoster):
    """A player added, one dropped, or one for the other. `names` has theirs by ESPN id, for the log."""

    kind: ClassVar[str] = "transaction"
    add: Optional[int]
    drop: Optional[int]
    names: Mapping[int, str] = field(default_factory=dict)
    # The ESPN day it shows on, when that isn't today: one sent after the day's first tip is next-day business at ESPN, so
    # today's board still has the player dropped
    shows_on: Optional[int] = None

    def logged(self) -> list[dict[str, Any]]:
        return _add_and_drop(self.add, self.drop, self.names)

    def key(self, team_id: int, state: LineupState) -> str:
        return attempt_key(team_id, "txn", state.scoring_period_id, state.roster_version, self.add or 0, self.drop or 0)

    def write(self, writer: RosterWriter, league_info: LeagueInfo, state: LineupState, key: str) -> Awaitable[WriterResult]:
        return writer.apply_transaction(league_info, state, self.add, self.drop, key)

    def day(self, state: LineupState) -> Optional[int]:
        return self.shows_on

    def day_unanswered(self, state: LineupState) -> Optional[int]:
        return self.shows_on

    def is_on(self, board: LineupState) -> bool:
        return shows(board, self.logged())

    async def allowed(self, team_id: int) -> None:
        """Raises when the user protects the player it drops, and when that can't be read."""
        await roster_protection.guard(team_id, self.drop, self.names.get(self.drop) if self.drop is not None else None)

    def taken(self, team_id: int) -> None:
        """Dime's cached read of the team ends as soon as ESPN may have made it."""
        from services.dime import events as ai_events
        ai_events.forget_roster(team_id)

    async def settled(self, team_id: int, state: LineupState) -> None:
        """The roster Dime's events are recorded for (usr.autopilot_rosters) follows, once the log is settled. One that
        lands on a later day leaves it as it is: today's board still has the dropped player, who plays out today, and
        lacks the added one, whose news Dime couldn't act on today. The first read of that day brings it up. Dime's cached
        read ends once more first: one made while the move was being checked may hold the board from before it. Never
        raises (`rosters.moved`)."""
        self.taken(team_id)
        if self.shows_on is not None and self.shows_on != state.scoring_period_id:
            return
        from services.dime import rosters as ai_rosters
        await ai_rosters.moved(team_id, self.add, self.drop)


class _AmongTheClaims(_ShownOnItsBoard[Claims]):
    """A move that the team's list of claims shows, and the roster doesn't: nobody has come or gone yet."""

    def read(self, by: By, state: LineupState, day: Optional[int]) -> Awaitable[Claims]:
        return get_provider_adapter(by.league_info.provider).waiver_claims(by.league_info, state, scoring_period_id=day)

    def day(self, state: LineupState) -> Optional[int]:
        return None                 # what waits is the same whichever day is asked for

    def day_unanswered(self, state: LineupState) -> Optional[int]:
        return None

    def taken(self, team_id: int) -> None:
        pass

    async def settled(self, team_id: int, state: LineupState) -> None:
        pass


@dataclass(frozen=True)
class Claim(_AmongTheClaims):
    """A claim on a player on waivers, and who goes for him if it is won. ESPN takes one without looking at the roster: whether
    there is room, and who else wants him, it settles when it runs the claims. It refuses a second one for the same two
    (`TRAN_DUPLICATE_PENDING_TRANSACTION`), so a claim that got no answer may be sent again."""

    kind: ClassVar[str] = "claim"
    add: int
    drop: Optional[int]
    names: Mapping[int, str] = field(default_factory=dict)

    def logged(self) -> list[dict[str, Any]]:
        return _add_and_drop(self.add, self.drop, self.names)

    def key(self, team_id: int, state: LineupState) -> str:
        return attempt_key(team_id, "claim", state.scoring_period_id, self.add, self.drop or 0)

    def write(self, writer: RosterWriter, league_info: LeagueInfo, state: LineupState, key: str) -> Awaitable[WriterResult]:
        return writer.apply_claim(league_info, state, self.add, self.drop, key)

    def is_on(self, board: Claims) -> bool:
        return board.waiting(None, self.add, self.drop) is not None

    def unseen(self, board: Optional[Claims], state: LineupState, result: WriterResult) -> Claims:
        """The claim as ESPN's answer to it had it."""
        return Claims(pending=(PendingClaim(result.claim_id, self.add, self.drop),) if result.claim_id else ())

    async def allowed(self, team_id: int) -> None:
        """Raises when the user protects the player it would drop, and when that can't be read."""
        await roster_protection.guard(team_id, self.drop, self.names.get(self.drop) if self.drop is not None else None)


@dataclass(frozen=True)
class ClaimBack(_AmongTheClaims):
    """A claim of the team's taken back before ESPN runs it. One that isn't waiting any more is refused
    (`TRAN_NOT_FOUND`), whatever became of it."""

    kind: ClassVar[str] = "claim_cancel"
    claim_id: str
    add: int
    drop: Optional[int]
    names: Mapping[int, str] = field(default_factory=dict)

    def logged(self) -> list[dict[str, Any]]:
        return _add_and_drop(self.add, self.drop, self.names)

    def key(self, team_id: int, state: LineupState) -> str:
        return attempt_key(team_id, "claim_cancel", self.claim_id)

    def write(self, writer: RosterWriter, league_info: LeagueInfo, state: LineupState, key: str) -> Awaitable[WriterResult]:
        return writer.cancel_claim(league_info, state, self.claim_id, key)

    def is_on(self, board: Claims) -> bool:
        return board.waiting(self.claim_id, self.add, self.drop) is None

    def made_unanswered(self, board: Claims) -> bool:
        """A claim leaves the list when ESPN runs it too, and may bring him then. So ESPN has to say that it was canceled."""
        ended = board.end_of(self.claim_id)
        return self.is_on(board) and ended is not None and ended.canceled

    def unseen(self, board: Optional[Claims], state: LineupState, result: WriterResult) -> Claims:
        return Claims()

    async def allowed(self, team_id: int) -> None:
        pass


@dataclass(frozen=True)
class By:
    """Whose team it is, and what asked for the move."""

    user_id: int
    team_id: int
    league_info: LeagueInfo
    roster_slots: Mapping[str, int]
    source: str                                 # the log's: db/models/roster_moves.py lists them
    trigger_player_id: Optional[int] = None     # the NBA id whose verdict a late scratch's swap answers


class Sent[Board](NamedTuple):
    board: Board            # ESPN's, after the move; when that can't be read, what is known without it (`Move.unseen`)
    shown: bool             # whether ESPN shows it: false, and it is made all the same
    log_id: int


# ------------------------------- the log (run in the executor) ------------------------------- #


def _note(user_id: int, team_id: int, day: date, period: Optional[int], source: str, moves: list[dict[str, Any]],
          key: Optional[str], kind: str = "lineup", trigger_player_id: Optional[int] = None) -> int:
    """The move's row, as a write that never came back until it is settled."""
    from db.models.roster_moves import RosterMove
    row = RosterMove.create(user=user_id, team=team_id, nba_date=day, scoring_period_id=period, source=source, kind=kind,
                            status="failed", moves=moves, error=IN_FLIGHT, idempotency_key=key,
                            trigger_player_id=trigger_player_id)
    return int(row.id)


def _settle(log_id: int, status: str, *, provider_status: Optional[int] = None, error: Optional[str] = None) -> None:
    from db.models.roster_moves import RosterMove
    (RosterMove.update(status=status, provider_status=provider_status, error=error, settled_at=datetime.now(timezone.utc))
     .where(RosterMove.id == log_id).execute())
    if status in signup_steps.SENT:
        signup_steps.move_sent(log_id)


def _took(log_id: int, provider_status: Optional[int]) -> None:
    """ESPN took it. Noted before the roster is read back, which can take seconds: if this process dies meanwhile, the row
    doesn't say that nothing went. `_settle` has the last word."""
    from db.models.roster_moves import RosterMove
    (RosterMove.update(status="applied_unverified", provider_status=provider_status, error="not_read_back",
                       settled_at=datetime.now(timezone.utc))
     .where(RosterMove.id == log_id).execute())


def shows(board: LineupState, moves: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a roster has the moves of a row, of either kind."""
    slots = {p.player_id: p.lineup_slot_id for p in board.players}
    return all(m["player_id"] in slots if m.get("action") == "add" else m["player_id"] not in slots if m.get("action") == "drop"
               else slots.get(m["player_id"]) == m["to_slot_id"] for m in moves)


# ------------------------------- the door ------------------------------- #


@contextmanager
def _league_told(team_id: int, log_id: int) -> Iterator[None]:
    """Around the call to the writer and all that follows it. The league's flow looks at the league again however this ends, by
    a deadline of the caller's or a database that is gone too, unless ESPN is known not to have the move."""
    may_be_made = True
    try:
        yield
    except (RosterWriteRejected, RosterWriteUnavailable, ProviderAuthError) as no:
        may_be_made = isinstance(no, RosterWriteUnknown)
        raise
    finally:
        if may_be_made:
            league_open.moved(team_id, log_id)


async def send[Board](move: Move[Board], by: By, state: LineupState, *,
                      before_send: Optional[Callable[[int], Awaitable[None]]] = None) -> Sent[Board]:
    """Make the move, from the board it was checked on. Raises RosterWriteRejected (ESPN said no), ProviderAuthError,
    RosterWriteUnavailable (it isn't made) and RosterWriteUnknown (nobody can say yet).

    `before_send(log_id)` runs once the row exists, right before the writer is called: a pickup claims its attempt there.
    When it raises, nothing is sent and the row says so."""
    if not state.nba_date or not state.scoring_period_id:
        raise RosterWriteBlocked(data={"reason": "no_scoring_period"})
    team_id, provider, moves = by.team_id, by.league_info.provider, move.logged()
    about = {"source": by.source, "team_id": team_id, "kind": move.kind}
    # The log has both days: a lineup went out as today's (ROSTER) when the two are equal, else as a later day's
    # (FUTURE_ROSTER). See LineupEditorService._board_to_write on ESPN's two todays
    days = {"scoring_period_id": state.scoring_period_id, "current_scoring_period_id": state.current_scoring_period_id}
    key = move.key(team_id, state)
    log_id = await run_db("move.note", _note, by.user_id, team_id, date.fromisoformat(state.nba_date),
                          state.scoring_period_id, by.source, moves, key, kind=move.kind,
                          trigger_player_id=by.trigger_player_id)

    def settle(status: str, provider_status: Optional[int] = None, error: Optional[str] = None) -> Awaitable[None]:
        return run_db("move.settle", _settle, log_id, status, provider_status=provider_status, error=error)

    try:
        await move.allowed(team_id)
        if before_send is not None:
            await before_send(log_id)
            # Again once the attempt is claimed: protecting can't cancel a pickup that is held, so a protection stored
            # meanwhile has to keep the drop from ESPN here
            await move.allowed(team_id)
    except Exception as exc:
        await settle("failed", error=f"not_sent: {exc}")
        raise

    with _league_told(team_id, log_id):
        try:
            with recorded(**about):
                result = await move.write(get_roster_writer(provider), by.league_info, state, key)
        except FantasyWriterRejected as exc:
            await settle("rejected", exc.espn_status, exc.message)
            raise RosterWriteRejected(message=exc.message, data={"espn_status": exc.espn_status,
                                                                 "espn_error_code": exc.espn_error_code}) from exc
        except FantasyWriterAuthRejected as exc:
            await settle("failed", exc.espn_status, "provider_auth_rejected")
            raise ProviderAuthError("espn", PROVIDER_AUTH_MESSAGES["espn"]) from exc
        except FantasyWriterUnavailable as exc:
            move.taken(team_id)         # it may have been
            try:
                found = await after_no_answer(exc, lambda: move.read(by, state, move.day_unanswered(state)),
                                              move.made_unanswered)
            except asyncio.CancelledError:
                await settle("failed", exc.espn_status, MAY_BE_MADE)
                raise
            await settle("failed" if found.board is None else "applied", exc.espn_status, found.says)
            if found.board is None:
                raise (RosterWriteUnavailable() if found.known else RosterWriteUnknown()) from exc
            await move.settled(team_id, state)
            return Sent(found.board, True, log_id)

        move.taken(team_id)
        try:
            await run_db("move.took", _took, log_id, result.espn_status)
            board, shown, reads = await read_until_shown(lambda: move.read(by, state, move.day(state)), move.is_on)
        except asyncio.CancelledError:
            # Dime's turn timing out, or a shutdown, while waiting for the move to show. ESPN took it: the row says so first
            await settle("applied_unverified", result.espn_status, "verify_read_cancelled")
            await move.settled(team_id, state)
            raise
        except Exception as exc:
            # ESPN took it and only the read-back failed: made, not seen, and the row says why
            await settle("applied_unverified", result.espn_status, f"verify_read_failed: {exc}")
            MOVE_SHOWN.refused(UNREAD, source=by.source, team=team_id, kind=move.kind)
            log.warning("move_not_read_back", **about, **days, log_id=log_id, espn_status=result.espn_status, error=str(exc))
            await move.settled(team_id, state)
            return Sent(move.unseen(None, state, result), False, log_id)

        await settle("applied" if shown else "applied_unverified", result.espn_status)
        MOVE_SHOWN(shown, source=by.source, team=team_id, kind=move.kind, why=f"not after {reads} reads")
        log.info("move_made", **about, **days, log_id=log_id, shown=shown, reads=reads, espn_status=result.espn_status,
                 idempotent_replay=result.idempotent_replay)
        await move.settled(team_id, state)
        return Sent(board if shown else move.unseen(board, state, result), shown, log_id)


# ------------------------------- writes nobody heard back from ------------------------------- #


def unanswered(status: str, error: Optional[str]) -> bool:
    """Whether a row says that its write failed, but ESPN may have taken it all the same."""
    return status == "failed" and error in UNANSWERED


def _made(moves: Sequence[Mapping[str, Any]]) -> set[tuple]:
    return {(m["player_id"], m.get("action") or m.get("to_slot_id")) for m in moves}


def unanswered_rows(team_id: int, day: date, source: str) -> list[Any]:
    """The writes of a source on a day that nobody has an answer for, newest first, less those made again since."""
    from db.models.roster_moves import COUNTED_AUTO_STATUSES, RosterMove
    rows = list(RosterMove.select().where((RosterMove.team == team_id) & (RosterMove.nba_date == day)
                                          & (RosterMove.source == source)).order_by(RosterMove.id.desc()))
    if source == "auto" and any(row.status in COUNTED_AUTO_STATUSES for row in rows):
        return []       # the day has its one lineup
    since = {move for row in rows if row.status in signup_steps.SENT for move in _made(row.moves)}
    return [row for row in rows if unanswered(row.status, row.error) and not _made(row.moves) <= since]


async def settle_unanswered(team_id: int, day: date, source: str,
                            load: Callable[[], Awaitable[tuple[LeagueInfo, Mapping[str, int]]]]) -> None:
    """Ask ESPN's roster about the day's writes that nobody has an answer for, and set those it shows to applied. `load`
    gives the league with its sign-in, and the roster's slots. Nothing is read when there are no such writes; raises what a read
    of the roster raises."""
    rows = await run_db("move.unanswered", unanswered_rows, team_id, day, source)
    if not rows:
        return
    league_info, roster_slots = await load()
    board = await get_provider_adapter(league_info.provider).read_lineup(team_id, league_info, fallback_slot_counts=roster_slots)
    if board.nba_date != day.isoformat():
        return
    found: set[tuple] = set()
    for row in rows:
        if (source == "auto" and found) or _made(row.moves) <= found or not shows(board, row.moves):
            continue        # one lineup a day counts, and a move that was tried twice was made once
        await run_db("move.settle", _settle, row.id, "applied", provider_status=row.provider_status)
        found |= _made(row.moves)
    log.info("moves_unanswered_settled", team_id=team_id, source=source, asked=len(rows), moves_found=len(found))
