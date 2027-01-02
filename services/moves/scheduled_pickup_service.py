"""
Scheduled pickups: a free-agent add (optionally with a drop) a user asked for on
a later ESPN day, made at the earliest moment the roster can take it.

    schedule       POST   /teams/{id}/pickups              check against today's board and the pool, store
    list_for_team  GET    /teams/{id}/pickups              pending rows + the last week's settled ones
    cancel         DELETE /teams/{id}/pickups/{pickup_id}  a pending row no attempt holds
    attempt        POST   /flows/pickups/{id}/attempt      one attempt at a due row (the Pickup object's timer)

When. Each pickup is a durable flow (services/steps/pickup_flow.py): it is scheduled once Restate has its command,
and a flow then stores the row. Its Pickup object holds a timer for its first attempt, and asks for an attempt when
it comes (POST /flows/pickups/{id}/attempt). While the row is still pending after one, the object times the
next at the later of the row's first attempt and its retry (or lease). Nothing scans for due rows.

Timing. ESPN counts a transaction for the day it is made only before that day's
first game: a swap sent after D-1's first tip-off leaves D-1's roster as it was
(the player dropped plays out D-1) and takes effect for D. So the first attempt
for day D is the first tip-off of D-1, TIP_MARGIN after it and checked again on
the board it is sent from (the rollover into D-1, 3 AM ET, when D-1 has no
games), and the add and the drop go out as one transaction. On that attempt
today's locks are ESPN's business, not ours: the pre-checks skip them and
an ESPN refusal other than a full roster or a position limit gets one more try
at the rollover into D. Every attempt re-reads the board and the pool through a
manual transaction's checks (`RosterTransactionService._validate`) and goes out
through the same door (services/moves/move_door.py, looked for on D's board when sent the
day before), logged under source 'scheduled'. A waiver period
or a writer outage defers the row; a player who is gone settles it as `skipped`
— the no-op; D's first tip-off is the deadline. After the add, the player is seated in day D's
lineup through that door too (FUTURE_ROSTER while D is still ahead),
best effort: a seat that cannot be given never undoes an executed pickup.

Sending. A row's add/drop goes out at most once. Right before it is sent, the row
is checked and marked in one step (`_mark_in_flight`): still pending, still this
attempt's claim (`attempts` unchanged — every claim bumps it), no write out yet.
The mark is the write's audit id on the pending row, and the lease is renewed from
the send. Every settle and deferral is fenced the same way, so an attempt that lost
its row changes nothing and reports nothing. A write that got no answer — the
worker died, the writer timed out — keeps its mark, and the next attempt only reads
the board (the day before, D's board too, where a next-day swap shows): the player
on it settles the row executed (and seats him), his absence settles it failed
`interrupted`. Only a writer that was provably never reached (no
free slot, no connection) clears the mark, so that retry may send.

Waiver claims. He may still be on waivers on the evening before D and clear as D begins. An owner who said so when
scheduling (`claim_on_waivers`) has him claimed then, in place of the add: the claim goes out as the add would, and the row
stays pending with ESPN's id for it (`claim_id`, its audit id kept) until ESPN has run the league's claims, early on D
(services/moves/pickup_claims.py). Won: executed, and seated on D. Lost: settled with ESPN's reason. Every other pickup
waits for him to clear, as does one that ESPN refused the claim of. A claim whose answer was lost is asked about, and
put in again when it isn't there: ESPN refuses a second one for the same two players.

Acquisition limits. Scheduling refuses, and an attempt skips, an add the league's limit
certainly leaves no room for (`services.leagues.acquisitions.budget_block`): the season used up, or
the matchup's adds used up for a day in the current matchup (a per-game-day limit is a
matchup total too). ESPN refusing an add as over the limit waits for the rollover into the
day when that day opens a new matchup, and is skipped otherwise (`on_limit_refusal`).

Stream lanes. A lane's decision that switches stores a pickup with the lane's id
(services/moves/stream_lane_service.py), and the lane's flow has the Pickup object time it. Settling a
lane's pickup tells the lane
(`note_pickup_settled`: an executed one moves its holder), and its result carries the lane
for the email. Scheduling refuses to drop the player an active lane holds its spot with. A
lane's pickup is made only while the lane is active: pausing or stopping it cancels the
pickup, and an attempt that finds the lane paused or ended cancels it instead of sending.

Cancelling. Refused while an attempt holds the row — claimed (reason
`in_progress`) and inside its lease, or with a write out — so a user told
"cancelled" never sees the move made anyway; the check and the update are one
statement, so a claim cannot slip between them. A pickup whose waiver claim is in has it taken back
at ESPN first (`take_back`); when that can't be done the pickup stays, and its owner is told so.

The rules (`attempt_window`, `on_refusal`, `pick_seat`) are pure and table-tested;
the repository functions run through `run_db`; the service composes them.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Literal, Optional, Union

import pytz
from metrics_client import in_a_row, metric
from peewee import fn

from cv_core.errors import AppError, ConflictError, NotFoundError, ProviderAuthError, ServiceUnavailableError
from cv_core.logging import get_logger
from cv_core.nba_calendar import FANTASY_DAY_ROLLOVER_ET, fantasy_day_start
from core.settings import settings
from db.base import db, run_db
from schemas.common import ApiStatus, LeagueInfo
from schemas.flows import SchedulePickup
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.scheduled_pickup import (
    PickupLane,
    PickupResult,
    SchedulePickupReq,
    ScheduledPickup,
    ScheduledPickupListData,
    ScheduledPickupListResp,
    ScheduledPickupPlayer,
    ScheduledPickupResp,
)
from services.moves import automation_settings, day_plan, move_door, pickup_claims, roster_protection, waiting_pickups
from services.leagues.acquisitions import budget_block, in_current_matchup, is_limit_refusal
from services.nba.availability_service import board_verdicts
from services.moves.daily_actions_service import has_open_seat
from services.clients.fantasy_writer_client import never_sent
from services.moves.lineup_editor_service import (
    RosterWriteDisabled,
    _load_team_for_job,
    _roster_slots,
    planner_players,
    slot_counts_of,
)
from services.leagues.lineup_planner import ACTIVE_SLOT_IDS, BENCH_SLOT_ID, Move, validate_moves
from services.leagues.lineup_read_service import LineupReadService
from services.leagues.espn_claims import Claims
from services.moves.move_door import (
    By,
    Claim,
    ClaimBack,
    RosterWriteBlocked,
    RosterWriteRejected,
    RosterWriteUnavailable,
    SlotMoves,
    Transaction,
)
from services.leagues.providers import get_provider_adapter, unavailable_message
from services.leagues.providers.identity import nba_ids_by_espn_id
from services.moves.roster_transaction_service import RosterTransactionInvalid, RosterTransactionService
from services.sports import BASKETBALL, SportFacts
from cv_core.espn_vocab import POSITION_MAP

log = get_logger("scheduled_pickup")

PENDING, EXECUTED, SKIPPED, FAILED, CANCELLED, EXPIRED = "pending", "executed", "skipped", "failed", "cancelled", "expired"
DEFERRED = "deferred"
IN_PROGRESS = "in_progress"         # a claimed row's reason while its attempt runs

EASTERN = pytz.timezone("US/Eastern")
ROLLOVER_ET = FANTASY_DAY_ROLLOVER_ET   # 3 AM ET: the ESPN fantasy day starts here, as schedule_service.get_nba_today counts it
RETRY = timedelta(minutes=10)
TIP_MARGIN = timedelta(minutes=2)   # the day-before swap waits this long past the first tip, clear of ESPN's cutoff
WAIVER_RETRY = timedelta(minutes=60)
WRITER_RETRY = timedelta(minutes=5)
LEASE = timedelta(minutes=5)        # a claimed row is invisible to another attempt this long (and due again when it ends)
MAX_ATTEMPTS = 48                   # one more for a row whose write is out: a read-only attempt that confirms it
RECENT_DAYS = 7
ROSTER_FULL_CODE = "TRAN_ROSTER_FULL"
POSITION_LIMIT_CODE = "TRAN_ROSTER_POSITION_LIMIT_EXCEEDED"   # waiting changes nothing


# ------------------------------- errors ------------------------------- #


class ScheduledPickupInvalid(AppError):
    """The board or the pool refuses the pickup before it is stored. `data.reason` is one
    of: not_future, no_scoring_period, same_player, add_already_on_roster, add_not_found,
    add_not_available, drop_not_on_roster, acquisition_limit, drop_is_lane_holder, league_bids."""

    status_code = 422
    api_status = ApiStatus.VALIDATION_ERROR
    error_code = "SCHEDULED_PICKUP_INVALID"
    default_message = "That pickup cannot be scheduled"
    log_level = "info"


class ScheduledPickupDuplicate(ConflictError):
    error_code = "SCHEDULED_PICKUP_DUPLICATE"
    default_message = "A pickup for that player is already scheduled"


class ScheduledPickupNotPending(ConflictError):
    error_code = "SCHEDULED_PICKUP_NOT_PENDING"
    default_message = "That pickup is no longer pending"


class ScheduledPickupInProgress(ConflictError):
    error_code = "SCHEDULED_PICKUP_IN_PROGRESS"
    default_message = "That pickup is being attempted right now and cannot be cancelled — check back in a few minutes"


class ScheduledPickupClaimKept(ServiceUnavailableError):
    error_code = "SCHEDULED_PICKUP_CLAIM_KEPT"
    default_message = ("ESPN couldn't be reached to take the waiver claim back, so it is still in and the pickup stays. "
                       "Try again in a minute, or cancel the claim on ESPN")


class ClaimLost(Exception):
    """The row stopped being this attempt's before its write was sent — the user cancelled it, or
    a later run claimed it once the lease ran out. Nothing is sent, and the attempt reports nothing."""


def _invalid(reason: str, message: str, player_id: Optional[int] = None) -> ScheduledPickupInvalid:
    return ScheduledPickupInvalid(message=message, data={"reason": reason, "player_id": player_id})


# ------------------------------- rules (pure) ------------------------------- #


def et_at(d: date, t: time) -> datetime:
    """A wall-clock Eastern moment on `d`, as a UTC-aware datetime."""
    return EASTERN.localize(datetime.combine(d, t)).astimezone(timezone.utc)


def rollover_at(d: date) -> datetime:
    """When the ESPN fantasy day `d` begins (3 AM ET, cv-core's `fantasy_day_start`), as UTC."""
    return fantasy_day_start(d)


def _audit_source(row: Any) -> str:
    """The usr.roster_moves source of the executor's writes for a pickup: 'autopilot' for one Dime
    scheduled on its own (migration 0044), 'scheduled' for every other."""
    return "autopilot" if getattr(row, "made_by_autopilot", False) else "scheduled"


SETTLED = metric(
    "pickup.settled", "A scheduled pickup that ended: how long after it could first go", subject="by", unit="s",
    alert=in_a_row(1, level="warning", title="A pickup wasn't made in time",
                   do="The detail has the pickup, the why what it waited for. day_passed, or deadline alone: not tried in "
                      "time, so look at the Pickup flow in Restate. provider_error: ESPN couldn't be read. "
                      "writer_unavailable or interrupted: the writer's log, and the team's board, since the move may have "
                      "gone through. claim_in: ESPN never ran the waiver claim. claim_failed: it gave a reason that "
                      "pickup_claims.LOST lacks. Tell the team's owner if a day was lost."))
# What a pickup may wait for until its deadline with nothing wrong: he never cleared, the league had no adds left, ESPN
# said no, or writes are turned off
NORMAL_WAITS = frozenset({"add_on_waivers", "add_locked", "drop_locked", "acquisition_limit", "espn_rejected",
                          "can_write:writes_disabled"})


def _record(row: Any, now: datetime, status: str, reason: Optional[str], waited_for: Optional[str] = None) -> None:
    """How a pickup ended, by codes and never the words beside them. Out of time or out of attempts is a failure, unless
    what it `waited_for` is normal. So is a write that ESPN never showed. Any other end but the pickup made is a no that
    has its reason (he was gone, the roster was full), and a cancelled one isn't recorded at all."""
    first = row.not_before_at
    said: dict[str, Any] = {"value": round((now - first).total_seconds()) if first else None, "team": row.team_id,
                            "by": "lane" if getattr(row, "lane_id", None) else _audit_source(row),
                            "detail": {"pickup": row.id, "attempts": row.attempts}}
    why = f"{reason}: {waited_for}" if waited_for else reason or status
    if status == EXECUTED:
        SETTLED.ok(**said)
    elif ((status == EXPIRED or reason in ("max_attempts", "interrupted", pickup_claims.CLAIM_FAILED, pickup_claims.CLAIM_UNSEEN))
          and waited_for not in NORMAL_WAITS):
        SETTLED.failed(why, **said)
    else:
        SETTLED.refused(why, **said)


def _lease_from_now(now: datetime) -> datetime:
    """A lease that runs LEASE from this moment in real time: `now` is the run's clock, read at its
    start, and rows earlier in the batch may have used up the claim's lease. Never shorter than
    one from `now` (the dogfood override may be ahead of the wall clock)."""
    return max(now, datetime.now(timezone.utc)) + LEASE


@dataclass(frozen=True)
class AttemptWindow:
    not_before_at: datetime
    deadline_at: Optional[datetime]
    rule: str                        # first_tip_prev | rollover_into_prev


def attempt_window(
    nba_date: date,
    *,
    first_tip: Callable[[date], Optional[time]],
) -> AttemptWindow:
    """When the executor first tries a pickup for `nba_date` (day D), and when it gives up.

    The first attempt is D-1's first tip-off (TIP_MARGIN after it), after which an ESPN
    transaction counts for D and the player dropped still plays out D-1. A D-1 without
    games means the rollover into D-1. The deadline is D's own first tip-off; None when
    the schedule has no row for D, and the executor then expires the row once the board's
    day has passed D. The executor checks D-1's first tip again on the board it sends from.
    """
    prev = nba_date - timedelta(days=1)
    tip = first_tip(prev)
    if tip:
        start, rule = et_at(prev, tip) + TIP_MARGIN, "first_tip_prev"
    else:
        start, rule = rollover_at(prev), "rollover_into_prev"
    tip_d = first_tip(nba_date)
    deadline = et_at(nba_date, tip_d) if tip_d else None
    return AttemptWindow(not_before_at=start, deadline_at=deadline, rule=rule)


@dataclass(frozen=True)
class Decision:
    action: str                      # settle | defer | add_only
    status: Optional[str] = None     # settle: the row's final status
    reason: Optional[str] = None     # settle / add_only: why
    after: Optional[timedelta] = None  # defer: relative
    at: Optional[datetime] = None      # defer: absolute (the rollover)


def on_refusal(reason: str, *, period: int, day: int, nba_date: date, seat_free: bool) -> Decision:
    """What a pre-send refusal (`RosterTransactionInvalid.data.reason`) means for a scheduled row
    attempted on ESPN day `period` for day `day`."""
    before_day = period < day
    if reason == "add_locked":
        if before_day:
            return Decision("defer", at=rollover_at(nba_date))   # locks clear when the day rolls
        return Decision("settle", EXPIRED, "locked_on_day")       # his game on D already started
    if reason == "drop_locked":
        if before_day:
            return Decision("defer", at=rollover_at(nba_date))
        return Decision("add_only", reason="drop_locked") if seat_free else Decision("settle", SKIPPED, "drop_locked")
    if reason == "add_on_waivers":
        return Decision("defer", after=WAIVER_RETRY)
    if reason in ("add_not_found", "add_not_available"):
        return Decision("settle", SKIPPED, "unavailable")           # the no-op
    if reason == "add_already_on_roster":
        return Decision("settle", SKIPPED, "already_on_roster")
    if reason == "drop_not_on_roster":
        return Decision("add_only", reason="drop_missing") if seat_free else Decision("settle", SKIPPED, "drop_missing")
    if reason == roster_protection.DROP_PROTECTED:
        # The user protected him after scheduling (protecting cancels the pickup; this catches one
        # claimed at that moment): never dropped, so an add only into an open seat, else nothing.
        return (Decision("add_only", reason=roster_protection.DROP_PROTECTED) if seat_free
                else Decision("settle", SKIPPED, roster_protection.DROP_PROTECTED))
    return Decision("settle", FAILED, reason)                       # nothing_to_do / same_player: not storable


def on_limit_refusal(acq: Optional[AcquisitionState], *, period: int, day: int, nba_date: date) -> Decision:
    """ESPN refused the add for day `day` (on `nba_date`), attempted on ESPN day `period`, as over
    its acquisition limit. Before the day itself, the rollover into it brings a fresh allowance
    when the day opens a new matchup: wait for it. Otherwise nothing frees up before the day's
    games: skipped."""
    has_matchup_limit = acq is not None and (acq.limit is not None or acq.per_game_day is not None)
    fresh = has_matchup_limit and not in_current_matchup(acq, nba_date)
    if period < day and fresh:
        return Decision("defer", at=rollover_at(nba_date))
    return Decision("settle", SKIPPED, "acquisition_limit")


def pick_seat(state: LineupState, player: LineupPlayer, preferred: Optional[int]) -> Optional[int]:
    """The active slot to give `player` on `state`'s board: the one he was scheduled to
    replace when it is open and he is eligible, else the first eligible active slot with
    room (lowest id first, so UT stays free). None when nothing is open."""
    counts = slot_counts_of(state)
    taken = Counter(p.lineup_slot_id for p in state.players if p.player_id != player.player_id)
    eligible = {s for s in player.eligible_slot_ids if s in ACTIVE_SLOT_IDS}

    def is_open(slot: int) -> bool:
        return slot in eligible and taken.get(slot, 0) < int(counts.get(slot, 0) or 0)

    if preferred is not None and is_open(preferred):
        return preferred
    for slot in sorted(eligible):
        if is_open(slot):
            return slot
    return None


def without_locks(state: LineupState) -> LineupState:
    """`state`, a later day's board, with nobody locked: a lock on it is tonight's, not that day's."""
    return state.model_copy(update={"players": [p.model_copy(update={"locked": False}) for p in state.players]})


def without_tags(state: LineupState) -> LineupState:
    """`state` with no injury tag on a player whose team plays that day, for a lineup set before
    auto-lineup's time (`_start_for_idle`). ESPN's tag is still the last game's then: he may have
    sat it out and play this one. A starter keeps his slot, and one on the bench is weighed by the
    engine's price for the day, which has his chance to play in it. A wrong guess here would stand:
    auto-lineup never benches a healthy starter to bring somebody back."""
    return state.model_copy(update={"players": [
        p.model_copy(update={"injury_status": None}) if p.has_game_today else p for p in state.players]})


Verdicts = dict[int, tuple[str, Optional[str]]]                # NBA id -> (our verdict, the one before it)


def starters_stand(state: LineupState, verdicts: Optional[Verdicts]) -> tuple[LineupState, Optional[Verdicts]]:
    """`state` and our `verdicts` with nothing said against a starter whose team plays, so that only one with
    no game may sit: what the box on the desk's tray promises. Without auto-lineup nobody would put a starter
    back who is cleared after all. The others keep theirs, the pickup himself among them."""
    stand = [p for p in state.players if p.has_game_today and p.lineup_slot_id in ACTIVE_SLOT_IDS]
    ids, known = {p.player_id for p in stand}, {p.nba_player_id for p in stand}
    players = [p.model_copy(update={"injury_status": None}) if p.player_id in ids else p for p in state.players]
    left = {nba_id: verdict for nba_id, verdict in (verdicts or {}).items() if nba_id not in known}
    return state.model_copy(update={"players": players}), left or None


# ------------------------------- DB (run in the executor) ------------------------------- #


def _model():
    from db.models.scheduled_pickups import ScheduledPickup as Row
    return Row


def _due_clause(Row, now: datetime):
    return ((Row.status == PENDING) & (Row.not_before_at <= now)
            & (Row.next_attempt_at.is_null(True) | (Row.next_attempt_at <= now)))


def _claim_due(now: datetime, pickup_id: int):
    """The row, leased to this attempt, if it is due: bump attempts, push next_attempt_at by the
    lease, mark the attempt running (reason IN_PROGRESS, which a cancel waits out). None when it
    isn't due, has ended, or another attempt holds it (nothing sees it as due until the lease ends),
    and None while another of the team's pickups is being attempted: two at once would read the same
    board and pick the same seat. The team row's lock makes looking and claiming one step.

    A due row that has used up its attempt budget is not claimed again — its last attempts died
    before they could settle or defer it (where `_defer` enforces the budget). It settles here
    as failed max_attempts, keeping its last reason in `detail`, and comes back settled for the
    attempt to report (not while its waiver claim may be in: `pickup_claims.may_give_up`). A row
    whose write is out is still claimed once past the budget: that attempt only reads the board, and
    learns whether the write landed.

    The claimed row's `put_off_for` is the reason it was last put off for, for the metric. None when
    it was never tried, or when this try comes so late that the wait itself is what went wrong."""
    from cv_core.db.models.teams import Team

    Row = _model()
    due = _due_clause(Row, now) & (Row.id == pickup_id)
    with db.atomic():
        over = (Row.attempts >= MAX_ATTEMPTS) & (Row.audit_id.is_null(True) | (Row.attempts > MAX_ATTEMPTS))
        worn = Row.select().where(due & over).first()
        if worn is not None and pickup_claims.may_give_up(worn, worn.reason, now):
            spent = list(Row.update(status=FAILED, reason="max_attempts", detail=fn.CONCAT_WS(": ", Row.reason, Row.detail),
                                    next_attempt_at=None, updated_at=now)
                         .where(due & over).returning(Row).execute())
            if spent:
                return spent[0]
        row = Row.select(Row.team, Row.reason, Row.next_attempt_at).where(due).first()
        if row is None:
            return None
        Team.select(Team.team_id).where(Team.team_id == row.team_id).for_update().first()
        if (Row.select(Row.id).where((Row.team == row.team_id) & (Row.id != pickup_id) & (Row.status == PENDING)
                                     & (Row.reason == IN_PROGRESS) & (Row.next_attempt_at > now)).exists()):
            return None
        rows = list(Row.update(next_attempt_at=now + LEASE, attempts=Row.attempts + 1, last_attempt_at=now,
                               reason=IN_PROGRESS, updated_at=now)
                    .where(due).returning(Row).execute())
        if not rows:
            return None
        in_time = row.next_attempt_at is not None and now - row.next_attempt_at < RETRY
        rows[0].put_off_for = row.reason if in_time else None
        return rows[0]


def _held(Row, pickup_id: int, attempts: int):
    """The row is still the attempt's that claimed it: pending (no cancel landed) and not claimed
    again since — every claim bumps `attempts`, which makes it the claim's fencing token."""
    return (Row.id == pickup_id) & (Row.status == PENDING) & (Row.attempts == attempts)


def _mark_in_flight(pickup_id: int, attempts: int, audit_id: int, now: datetime, lease_until: datetime) -> bool:
    """The last check before a write is sent, and its record: store the write's audit id on the
    row while it is still this attempt's and no write is out yet. True = send. On a pending row
    the audit id is the in-flight mark the next attempt confirms from the board; the renewed
    lease keeps every other run off the row while the write is out."""
    Row = _model()
    return bool(Row.update(audit_id=audit_id, next_attempt_at=lease_until, updated_at=now)
                .where(_held(Row, pickup_id, attempts) & Row.audit_id.is_null(True)).execute())


def _settle_row(pickup_id: int, attempts: int, now: datetime, *, status: str, reason: Optional[str] = None,
                detail: Optional[str] = None, audit_id: Optional[int] = None, claim_id: Optional[str] = None,
                lineup_audit_id: Optional[int] = None, seated_slot_id: Optional[int] = None,
                executed_at: Optional[datetime] = None) -> bool:
    """False when the row is no longer this attempt's (nothing changed)."""
    Row = _model()
    return bool(Row.update(status=status, reason=reason, detail=detail, audit_id=audit_id, claim_id=claim_id,
                           lineup_audit_id=lineup_audit_id, seated_slot_id=seated_slot_id,
                           executed_at=executed_at, next_attempt_at=None, updated_at=now)
                .where(_held(Row, pickup_id, attempts)).execute())


def _defer_row(pickup_id: int, attempts: int, now: datetime, when: datetime, reason: str,
               detail: Optional[str], audit_id: Optional[int], claim_id: Optional[str] = None) -> bool:
    """`audit_id` stays on a row whose write is out (the next attempt confirms it) or whose waiver
    claim is in (`claim_id`, too), and is None otherwise. False when the row is no longer this
    attempt's (nothing changed)."""
    Row = _model()
    return bool(Row.update(next_attempt_at=when, reason=reason, detail=detail, audit_id=audit_id, claim_id=claim_id,
                           updated_at=now)
                .where(_held(Row, pickup_id, attempts)).execute())


def _claim_sent(audit_id: int) -> Optional[tuple[int, Optional[int]]]:
    """Whom the waiver claim that went out as this write adds, and whom it drops. None when the write isn't a claim."""
    from db.models.roster_moves import RosterMove
    move = RosterMove.get_or_none((RosterMove.id == audit_id) & (RosterMove.kind == Claim.kind))
    if move is None:
        return None
    who = {m["action"]: m["player_id"] for m in move.moves}
    return who["add"], who.get("drop")


def _claim_taken(audit_id: int) -> None:
    """ESPN has the claim, whatever its row in the log of moves says: the answer to it was lost, or it came twice."""
    from db.models.roster_moves import RosterMove
    RosterMove.update(status="applied", error=None).where((RosterMove.id == audit_id) & (RosterMove.kind == Claim.kind)
                                                          & (RosterMove.status != "applied")).execute()


def _claim_over(audit_id: int, why: str) -> None:
    """A claim that ESPN took came to nothing: its row in the log of moves says so (db/models/roster_moves.py)."""
    from db.models.roster_moves import RosterMove
    RosterMove.update(status="rejected", error=why).where((RosterMove.id == audit_id) & (RosterMove.kind == Claim.kind)).execute()


def _unmark(pickup_id: int, attempts: int, now: datetime) -> bool:
    """Take the write off a row whose waiver claim isn't at ESPN, so that this attempt may send. False when the row is no
    longer this attempt's."""
    Row = _model()
    return bool(Row.update(audit_id=None, claim_id=None, updated_at=now).where(_held(Row, pickup_id, attempts)).execute())


def _hold_claim(team_id: int, pickup_id: int, now: datetime):
    """The team's pending row with a waiver claim in, leased to a cancel as an attempt leases it, and the reason and the
    next attempt it had: what it goes back to when the claim can't be taken back. None when it has no claim in, or an
    attempt holds it."""
    Row = _model()
    with db.atomic():
        row = (Row.select(Row.reason, Row.next_attempt_at)
               .where((Row.id == pickup_id) & (Row.team == team_id) & (Row.status == PENDING) & Row.claim_id.is_null(False))
               .for_update().first())
        if row is None or (row.reason == IN_PROGRESS and row.next_attempt_at is not None and row.next_attempt_at > now):
            return None
        held = list(Row.update(next_attempt_at=now + LEASE, attempts=Row.attempts + 1, reason=IN_PROGRESS, updated_at=now)
                    .where(Row.id == pickup_id).returning(Row).execute())
        return held[0], row.reason, row.next_attempt_at


def _list_pickups(team_id: int, since: datetime) -> list:
    Row = _model()
    return list(Row.select()
                .where((Row.team == team_id) & ((Row.status == PENDING) | (Row.updated_at >= since)))
                .order_by(Row.created_at.desc()))


def _cancel_pickup(team_id: int, pickup_id: int, now: datetime):
    """(prior status, row) for the team's row, or None when it is not theirs. A pending row an
    attempt holds is left as it is, prior IN_PROGRESS: claimed and inside its lease (a dead
    attempt's ran out), or with a write out, whose outcome only the next attempt can learn."""
    Row = _model()
    row = Row.get_or_none((Row.id == pickup_id) & (Row.team == team_id))
    if row is None:
        return None
    if row.status != PENDING:
        return row.status, row
    no_attempt_running = ((fn.COALESCE(Row.reason, "") != IN_PROGRESS) | Row.next_attempt_at.is_null(True)
                          | (Row.next_attempt_at <= now))
    changed = (Row.update(status=CANCELLED, next_attempt_at=None, updated_at=now)
               .where((Row.id == pickup_id) & (Row.status == PENDING) & Row.audit_id.is_null(True)
                      & no_attempt_running).execute())
    row = Row.get_by_id(pickup_id)
    if changed:
        return PENDING, row
    return (IN_PROGRESS if row.status == PENDING else row.status), row


def _window_for(nba_date: date, facts: SportFacts = BASKETBALL) -> AttemptWindow:
    return attempt_window(nba_date, first_tip=facts.first_start)


def _lane_holders(team_id: int) -> set[int]:
    """The players active stream lanes hold their spots with, whom no pickup may drop."""
    from db.models.stream_lanes import active_lane_holders
    return active_lane_holders(team_id)


def _lane_status(lane_id: int) -> Optional[str]:
    from db.models.stream_lanes import StreamLane
    lane = StreamLane.get_or_none(StreamLane.id == lane_id)
    return lane.status if lane is not None else None


def _automation(user_id: int, team_id: int) -> automation_settings.AutomationSettings:
    return automation_settings.read([user_id]).of(user_id, team_id)


def _nba_ids(rows) -> dict[int, int]:
    ids = {r.add_player_id for r in rows} | {r.drop_player_id for r in rows if r.drop_player_id}
    return nba_ids_by_espn_id(sorted(ids))


# ------------------------------- shapes ------------------------------- #


def _player(player_id: Optional[int], name: Optional[str], team: Optional[str],
            nba_ids: Optional[dict[int, int]] = None) -> Optional[ScheduledPickupPlayer]:
    if player_id is None:
        return None
    return ScheduledPickupPlayer(player_id=player_id, name=name or str(player_id), team=team,
                                 nba_player_id=(nba_ids or {}).get(player_id))


def _slot_name(slot_id: Optional[int]) -> Optional[str]:
    return POSITION_MAP.get(slot_id) if slot_id is not None else None


def to_schema(row, nba_ids: Optional[dict[int, int]] = None) -> ScheduledPickup:
    return ScheduledPickup(
        id=row.id, team_id=row.team_id, scoring_period_id=row.scoring_period_id, nba_date=row.nba_date,
        status=row.status, reason=row.reason, detail=row.detail,
        add=_player(row.add_player_id, row.add_name, row.add_team, nba_ids),
        drop=_player(row.drop_player_id, row.drop_name, row.drop_team, nba_ids),
        not_before_at=row.not_before_at, deadline_at=row.deadline_at, next_attempt_at=row.next_attempt_at,
        attempts=row.attempts, audit_id=row.audit_id, lineup_audit_id=row.lineup_audit_id,
        seated_slot_id=row.seated_slot_id, seated_slot=_slot_name(row.seated_slot_id),
        created_at=row.created_at, executed_at=row.executed_at, lane_id=getattr(row, "lane_id", None),
        start_over_idle=bool(getattr(row, "start_over_idle", False)),
        claim_on_waivers=bool(getattr(row, "claim_on_waivers", False)),
    )


class NoClaim(Enum):
    NO_CLAIM = "no_claim"


NO_CLAIM = NoClaim.NO_CLAIM         # `_follow_claim`: no claim is in, and the attempt may send


@dataclass(frozen=True)
class Seated:
    lineup_audit_id: Optional[int] = None
    slot_id: Optional[int] = None
    note: Optional[str] = None


# ------------------------------- service ------------------------------- #


class ScheduledPickupService:

    # ---- the user's routes ----

    @staticmethod
    async def schedule(team, league_info: LeagueInfo, req: SchedulePickupReq, *,
                       by_autopilot: bool = False, before_send: Optional[Callable[[int], Awaitable[None]]] = None
                       ) -> ScheduledPickupResp:
        """`by_autopilot`: Dime schedules its own chip (services/dime/acting.py), through every check
        made here; the pickup is marked so, and the executor's writes for it are source autopilot.
        `before_send(pickup_id)` runs before the pickup's command goes out."""
        if not settings.roster_writes_enabled:
            raise RosterWriteDisabled()
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).transactions:
            raise RosterWriteBlocked(message=unavailable_message("roster_changes", league_info.provider),
                                     data={"reason": "provider_not_supported"})

        slots = _roster_slots(team)
        # Before the board: a pickup made between the two reads is then counted twice, never missed. The same player's
        # own pickup isn't counted, so that scheduling him twice is told as that
        waiting = await run_db("pickup.waiting", waiting_pickups.days, team.team_id, besides=req.add_player_id)
        state = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=slots)
        if not state.can_write:
            raise RosterWriteBlocked(data={"reason": state.write_blocked_reason})
        current = state.current_scoring_period_id or state.scoring_period_id
        if current is None or not state.nba_date:
            raise _invalid("no_scoring_period", "ESPN reports no current day for this league")
        day = req.scoring_period_id
        if day <= current:
            raise _invalid("not_future", f"Day {day} is not after today (day {current}) — use a roster "
                                         "transaction for today")
        # Bounds are the lineup reader's: today through the season's last day, else 400.
        _, nba_date = LineupReadService._requested_period(day, current, date.fromisoformat(state.nba_date),
                                                          state.final_scoring_period_id)

        add, drop = req.add_player_id, req.drop_player_id
        try:
            holder, pool_entry = await RosterTransactionService._validate(
                league_info, state, add, drop, for_future_day=True,
                protected=await roster_protection.ids(team.team_id) if drop is not None else frozenset())
        except RosterTransactionInvalid as exc:
            raise ScheduledPickupInvalid(message=exc.message, data=exc.data) from exc
        assert pool_entry is not None  # `add` is required, so _validate looked him up
        if drop is not None and holder is not None and drop in await run_db("pickup.lane_holder", _lane_holders,
                                                                            team.team_id):
            raise _invalid("drop_is_lane_holder", f"{holder.name} holds the spot a stream lane is streaming — "
                                                  "stop the lane to drop them", drop)
        blocked = budget_block(state.acquisitions, nba_date, pending=waiting)
        if blocked:
            raise _invalid("acquisition_limit", blocked)
        if req.claim_on_waivers and state.acquisitions is not None and state.acquisitions.bids:
            raise _invalid("league_bids", "This league bids for players on waivers, which Court Vision can't do yet. "
                                          f"Without the claim, {pool_entry.name} is added once he clears", add)
        if req.proposal_id is not None:
            # An AI desk chip: the same move it shows, still proposed, before the pickup is stored
            from services.dime import proposals  # the proposals module checks moves with this one
            await proposals.for_send(req.proposal_id, team.user_id, team.team_id, kind=proposals.SCHEDULED,
                                     add=add, drop=drop, scoring_period_id=day)

        window = await run_db("pickup.window", _window_for, nba_date)
        fields = dict(
            add_player_id=add, drop_player_id=drop, add_name=pool_entry.name, add_team=pool_entry.pro_team,
            drop_name=holder.name if holder else None, drop_team=holder.team if holder else None,
            scoring_period_id=day, nba_date=nba_date, not_before_at=window.not_before_at,
            deadline_at=window.deadline_at, made_by_autopilot=by_autopilot, start_over_idle=req.start_over_idle,
            claim_on_waivers=req.claim_on_waivers,
        )
        # Once Restate has it, it is scheduled: the flow stores the row and times its attempts
        from services.steps import pickup_flow
        stored = await pickup_flow.schedule(SchedulePickup(user_id=team.user_id, team_id=team.team_id, **fields),
                                            before_send)
        log.info("scheduled_pickup_created", team_id=team.team_id, pickup_id=stored.id, add=add, drop=drop,
                 day=day, nba_date=nba_date.isoformat(), rule=window.rule,
                 not_before_at=window.not_before_at.isoformat(), start_over_idle=req.start_over_idle,
                 claim_on_waivers=req.claim_on_waivers)
        if req.proposal_id is not None:
            from services.dime import proposals
            await proposals.mark_sent(req.proposal_id, pickup_id=stored.id)
        when = window.not_before_at.astimezone(EASTERN).strftime("%a %b %-d, %-I:%M %p ET")
        return ScheduledPickupResp(
            status=ApiStatus.SUCCESS,
            message=f"Pickup of {pool_entry.name} scheduled for ESPN day {day} — first attempt {when}",
            data=stored,
        )

    @staticmethod
    async def got_in(chip: Any) -> bool:
        """Whether the pickup a chip of Dime's names is stored, when the process that scheduled it died before
        it heard. If it isn't, it never will be (pickup_flow.got_in)."""
        from services.steps import pickup_flow
        from services.dime import proposals
        window = await run_db("pickup.window", _window_for, chip.nba_date)
        return await pickup_flow.got_in(chip.pickup_id, SchedulePickup(
            user_id=chip.user_id_id, team_id=chip.team_id_id, add_player_id=chip.add_player_id,
            drop_player_id=chip.drop_player_id, add_name=chip.add_name or "", add_team=chip.add_team,
            drop_name=chip.drop_name, drop_team=chip.drop_team, scoring_period_id=chip.scoring_period_id,
            nba_date=chip.nba_date, not_before_at=window.not_before_at, deadline_at=window.deadline_at,
            made_by_autopilot=True, start_over_idle=proposals.starts_over_idle(chip)))

    @staticmethod
    async def list_for_team(team) -> ScheduledPickupListResp:
        since = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
        rows = await run_db("pickup.list", _list_pickups, team.team_id, since)
        nba_ids = await run_db("pickup.nba_ids", _nba_ids, rows) if rows else {}
        pending = sorted((r for r in rows if r.status == PENDING), key=lambda r: (r.nba_date, r.id))
        recent = sorted((r for r in rows if r.status != PENDING), key=lambda r: r.updated_at, reverse=True)
        return ScheduledPickupListResp(
            status=ApiStatus.SUCCESS,
            message=f"{len(pending)} pending pickup(s)",
            data=ScheduledPickupListData(pending=[to_schema(r, nba_ids) for r in pending],
                                         recent=[to_schema(r, nba_ids) for r in recent]),
        )

    @staticmethod
    async def cancel(team, pickup_id: int, proposal_id: Optional[int] = None) -> ScheduledPickupResp:
        chip = None
        if proposal_id is not None:
            # Dime's cancel_pickup chip: checked to be this very pickup before anything changes
            from services.dime.steering import for_apply
            chip = await for_apply(proposal_id, team.user_id, team.team_id, "cancel_pickup", pickup_id=pickup_id)
        # The flow cancels it, after everything the team asked for before, and drops its timer
        from services.steps import pickup_flow
        outcome, stored = await pickup_flow.cancel(team.team_id, pickup_id)
        if outcome == "not_found" or stored is None:
            raise NotFoundError("SCHEDULED_PICKUP_NOT_FOUND", "Scheduled pickup not found")
        if outcome == "in_progress":
            raise ScheduledPickupInProgress(data={"status": stored.status, "pickup": stored.model_dump(mode="json")})
        if outcome == "claim_kept":
            raise ScheduledPickupClaimKept(data={"status": stored.status, "pickup": stored.model_dump(mode="json")})
        if outcome != "cancelled":
            raise ScheduledPickupNotPending(data={"status": stored.status, "pickup": stored.model_dump(mode="json")})
        log.info("scheduled_pickup_cancelled", team_id=team.team_id, pickup_id=pickup_id, proposal_id=proposal_id)
        if chip is not None:
            from services.dime import proposals
            await proposals.mark_sent(chip.id, pickup_id=pickup_id)
        return ScheduledPickupResp(status=ApiStatus.SUCCESS, message=f"Pickup of {stored.add.name} cancelled",
                                   data=stored)

    @staticmethod
    async def take_back(row, now: datetime, reason: Optional[str], next_attempt_at: Optional[datetime]
                        ) -> Literal["cancelled", "in_progress", "claim_kept"]:
        """Cancel a pickup whose waiver claim is in, held by `_hold_claim`: the claim is taken back at ESPN, and only then is
        the pickup cancelled. `in_progress`: ESPN has run the claim and given him to the team, and the next attempt says so.
        `claim_kept`: ESPN couldn't be reached, or wouldn't. The row goes back to what it was with both (`reason` and
        `next_attempt_at`), and if this process dies the next attempt finds what became of the claim."""
        try:
            how = await ScheduledPickupService._claim_back(row)
        except Exception as exc:
            log.warning("scheduled_pickup_claim_kept", pickup_id=row.id, team_id=row.team_id, claim_id=row.claim_id,
                        error=f"{type(exc).__name__}: {exc}")
            how = "claim_kept"
        if how != "cancelled":
            await run_db("pickup.defer", _defer_row, row.id, row.attempts, now, next_attempt_at or now,
                         reason or pickup_claims.CLAIM_IN, row.detail, row.audit_id, row.claim_id)
            return how
        await run_db("pickup.claim_over", _claim_over, row.audit_id, "taken_back")
        await run_db("pickup.settle", _settle_row, row.id, row.attempts, now, status=CANCELLED, audit_id=row.audit_id,
                     claim_id=row.claim_id)
        return how

    @staticmethod
    async def _claim_back(row) -> Literal["cancelled", "in_progress", "claim_kept"]:
        if not settings.roster_writes_enabled:
            return "claim_kept"
        league_info, slots = await run_db("pickup.job_team", _load_team_for_job, row.team_id, row.user_id)
        adapter = get_provider_adapter(league_info.provider)
        state = await adapter.read_lineup(row.team_id, league_info, fallback_slot_counts=slots, with_values=False)
        add, drop = await run_db("pickup.claim_sent", _claim_sent, row.audit_id) or (row.add_player_id, row.drop_player_id)
        names = {row.add_player_id: row.add_name, **({row.drop_player_id: row.drop_name} if row.drop_player_id else {})}
        try:
            await move_door.send(ClaimBack(row.claim_id, add, drop, names),
                                 By(row.user_id, row.team_id, league_info, slots, _audit_source(row)), state)
        except RosterWriteRejected:
            # It isn't waiting any more: run, or taken back on ESPN. A claim that gave him to the team is no longer a claim
            stands = await ScheduledPickupService._claim_stands(row, (add, drop), state, league_info, adapter)
            # Unseen: ESPN is running the claims, and it may still give him to the team
            return {"waits": "claim_kept", "unseen": "claim_kept", "won": "in_progress", "lost": "cancelled"}[stands.how]
        return "cancelled"

    # ---- an attempt ----

    @staticmethod
    async def attempt_claimed(row, now: datetime) -> Optional[PickupResult]:
        """One claimed row's attempt, for the Pickup flow's attempt step (services/steps/pickup_flow.py). A
        row the claim settled over its attempt budget is reported, and nothing is read or sent; an
        attempt that raises is deferred. None: the row stopped being this attempt's, and its holder
        reports it."""
        from services.moves.stream_lane_service import StreamLaneService

        if row.status != PENDING:
            log.info("scheduled_pickup_settled", pickup_id=row.id, team_id=row.team_id, status=row.status,
                     reason=row.reason, attempts=row.attempts)
            _record(row, now, row.status, row.reason)
            lane = (await StreamLaneService.note_pickup_settled(row, row.status, row.reason, row.detail, now)
                    if getattr(row, "lane_id", None) else None)
            return ScheduledPickupService._result(row, row.status, row.reason, detail=row.detail,
                                                  audit_id=row.audit_id, lane=lane)
        try:
            return await ScheduledPickupService._execute_one(row, now)
        except Exception as exc:
            log.exception("scheduled_pickup_error", pickup_id=row.id, team_id=row.team_id, error=str(exc))
            return await ScheduledPickupService._defer(row, now, "error", detail=str(exc)[:300])

    @staticmethod
    async def _execute_one(row, now: datetime) -> Optional[PickupResult]:
        """One attempt at a claimed row. None when the row stopped being this attempt's under it
        (cancelled, or claimed by a later run once the lease ran out), or when its stream lane is no
        longer active and the row is cancelled here: nothing is sent then."""
        day, nba_date = row.scoring_period_id, row.nba_date
        settle, defer = ScheduledPickupService._settle, ScheduledPickupService._defer

        lane_id = getattr(row, "lane_id", None)
        if lane_id is not None and row.audit_id is None:
            # A lane paused or stopped since it scheduled this: the pause / stop cancels it, and this
            # catches one that slipped past them. Nothing is sent; a cancel is told to nobody.
            lane_status = await run_db("pickup.lane_status", _lane_status, lane_id)
            if lane_status != "active":
                if await run_db("pickup.settle", _settle_row, row.id, row.attempts, now, status=CANCELLED,
                                reason=f"lane_{lane_status or 'gone'}"):
                    log.info("scheduled_pickup_cancelled", pickup_id=row.id, team_id=row.team_id, lane_id=lane_id,
                             lane_status=lane_status)
                return None

        by_dime = bool(getattr(row, "made_by_autopilot", False)) and row.audit_id is None
        if by_dime:
            # Dime scheduled this itself: it goes only if Dime still acts on adds and drops here now
            # (a pause, the automation it was committed under below AI, or a switch turned off since
            # stops it). A user's pickup isn't asked.
            from services.dime import acting
            stop = await acting.pickup_block(row.team_id, row.user_id, row.id)
            if stop is not None:
                return await settle(row, now, SKIPPED, stop[0], detail=stop[1])

        try:
            league_info, slots = await run_db("pickup.job_team", _load_team_for_job, row.team_id, row.user_id)
        except NotFoundError:
            return await settle(row, now, FAILED, "team_not_found")
        team_name = league_info.team_name or ""
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).transactions:
            return await settle(row, now, FAILED, "provider_not_supported", team_name=team_name)

        try:
            state = await adapter.read_lineup(row.team_id, league_info, fallback_slot_counts=slots)
        except ProviderAuthError:
            if not pickup_claims.may_give_up(row, "auth_expired", now):     # signed in again, the owner can still call it off
                return await defer(row, now, "auth_expired", team_name=team_name)
            return await settle(row, now, FAILED, "auth_expired", team_name=team_name)
        except Exception as exc:
            return await defer(row, now, "provider_error", detail=str(exc)[:300], team_name=team_name)

        if row.audit_id is not None:
            claim = await run_db("pickup.claim_sent", _claim_sent, row.audit_id)
            if claim is None:
                # A write went out on an earlier attempt and was never settled — the worker died, or
                # the writer gave no answer. It is never sent again: the board says whether it landed.
                return await ScheduledPickupService._confirm_sent(row, now, state, league_info, slots, adapter,
                                                                  team_name=team_name)
            followed = await ScheduledPickupService._follow_claim(row, now, claim, state, league_info, slots, adapter,
                                                                  team_name=team_name)
            if followed is not NO_CLAIM:
                return followed

        period = state.scoring_period_id
        put_off_for = getattr(row, "put_off_for", None)
        if not state.can_write:
            blocked = f"can_write:{state.write_blocked_reason}"
            if state.write_blocked_reason in ("no_scoring_period", "writes_disabled"):
                return await defer(row, now, blocked, team_name=team_name)
            return await settle(row, now, FAILED, blocked, team_name=team_name)
        if period is None:
            return await defer(row, now, "no_scoring_period", team_name=team_name)
        if period > day:
            return await settle(row, now, EXPIRED, "day_passed", team_name=team_name, waited_for=put_off_for)
        if row.deadline_at is not None and now >= row.deadline_at:
            return await settle(row, now, EXPIRED, "deadline", team_name=team_name, waited_for=put_off_for)
        if period < day - 1:
            return await defer(row, now, "period_lag", team_name=team_name)

        add, drop = row.add_player_id, row.drop_player_id
        on_board = {p.player_id: p for p in state.players}
        note: Optional[str] = None

        if add in on_board:
            # Already here with no write of ours out (one that is out was confirmed above): the
            # user picked him up by hand. Nothing is sent.
            return await settle(row, now, SKIPPED, "already_on_roster", team_name=team_name)

        holder = on_board.get(drop) if drop is not None else None
        if drop is not None and holder is None:
            if not await ScheduledPickupService._goes_alone(row, state):
                return await settle(row, now, SKIPPED, "drop_missing", team_name=team_name)
            drop, note = None, "drop_missing"
        if period < day and state.nba_date and state.first_game_time_et:
            # The day before, the swap waits for today's first tip on the board's own schedule:
            # the window was fixed when the pickup was stored, and games can land or move since.
            # Sent before the tip it is same-day business on ESPN, and the player dropped loses
            # his game tonight. A day without games keeps its 02:00 send.
            tip = time.fromisoformat(state.first_game_time_et)
            tip_at = et_at(date.fromisoformat(state.nba_date), tip) + TIP_MARGIN
            if now < tip_at:
                return await defer(row, now, "before_first_tip", at=tip_at, team_name=team_name)
        # The day before, a swap after the first tip is next-day business on ESPN: the player
        # dropped plays out today whatever his lock says, so locks are only checked on D itself.
        check_locks = period == day

        # The league's add limit: skip what it certainly leaves no room for (ESPN's counter, read
        # with this board, already has every add made before this one).
        acq = state.acquisitions
        blocked = budget_block(acq, nba_date)
        if blocked:
            return await settle(row, now, SKIPPED, "acquisition_limit", detail=blocked, team_name=team_name)

        protected: frozenset[int] = frozenset()
        if drop is not None:
            try:
                protected = await roster_protection.ids(row.team_id)
            except Exception as exc:
                # The drop may be protected: nothing is sent until that can be read
                return await defer(row, now, "protections_unread", detail=str(exc)[:300], team_name=team_name)
            if drop in protected and lane_id is not None:
                # A lane's switch: protecting him stops the lane, and its add alone would leave the
                # lane's spot to no one. Nothing is sent; the lane ends at its next decision.
                return await settle(row, now, SKIPPED, roster_protection.DROP_PROTECTED,
                                    detail=roster_protection.refusal_words(holder.name if holder else "That player"),
                                    team_name=team_name)
        claim_day = pickup_claims.may_claim(row, period=period, acquisitions=acq)
        try:
            holder, pool_entry = await RosterTransactionService._validate(league_info, state, add, drop,
                                                                          check_locks=check_locks, protected=protected,
                                                                          claim_day=claim_day)
        except RosterTransactionInvalid as exc:
            decision = on_refusal(exc.data["reason"], period=period, day=day, nba_date=nba_date,
                                  seat_free=await ScheduledPickupService._goes_alone(row, state))
            if decision.action == "defer":
                return await defer(row, now, exc.data["reason"], after=decision.after, at=decision.at,
                                   detail=exc.message, team_name=team_name)
            if decision.action == "settle":
                return await settle(row, now, decision.status, decision.reason, detail=exc.message, team_name=team_name)
            drop, note = None, decision.reason                       # add_only
            try:
                holder, pool_entry = await RosterTransactionService._validate(league_info, state, add, None,
                                                                              check_locks=check_locks, claim_day=claim_day)
            except RosterTransactionInvalid as exc2:
                second = on_refusal(exc2.data["reason"], period=period, day=day, nba_date=nba_date, seat_free=False)
                if second.action == "defer":
                    return await defer(row, now, exc2.data["reason"], after=second.after, at=second.at,
                                       detail=exc2.message, team_name=team_name)
                return await settle(row, now, second.status or FAILED, second.reason, detail=exc2.message,
                                    team_name=team_name)
        assert pool_entry is not None

        claiming = pool_entry.status == "WAIVERS"        # `_validate` let him through for a claim
        # Where he should sit on day D: the seat of the player he replaces, read before the add changes it.
        preferred = (await ScheduledPickupService._holder_slot_on_day(row, league_info, slots, adapter, holder, period)
                     if not claiming else None)

        async def last_check(audit_id: int) -> None:
            # Right before the write leaves: the row must still be this attempt's, and takes the
            # in-flight mark, or nothing is sent.
            lease_until = _lease_from_now(now)
            if not await run_db("pickup.in_flight", _mark_in_flight, row.id, row.attempts, audit_id, now, lease_until):
                raise ClaimLost("the pickup was cancelled or claimed by another run before its write was sent")
            row.audit_id, row.next_attempt_at = audit_id, lease_until

        names = {p.player_id: p.name for p in state.players}
        names[pool_entry.player_id] = pool_entry.name
        by = By(row.user_id, row.team_id, league_info, slots, _audit_source(row))
        try:
            if claiming:
                claims, _, _ = await move_door.send(Claim(add, drop, names), by, state, before_send=last_check)
                return await ScheduledPickupService._claim_is_in(row, now, claims, add, drop, team_name=team_name)
            _, verified, audit_id = await move_door.send(
                Transaction(add, drop, names, shows_on=day if period < day else None), by, state, before_send=last_check)
        except ClaimLost:
            log.warning("scheduled_pickup_claim_lost", pickup_id=row.id, team_id=row.team_id, step="send")
            return None
        except RosterTransactionInvalid as exc:
            # The check before ESPN (the roster lock): protected since this attempt's own check.
            # Nothing was sent, so the in-flight mark the last check may have set comes off with it.
            row.audit_id = None
            return await settle(row, now, SKIPPED, exc.data.get("reason") or "refused", detail=exc.message,
                                team_name=team_name)
        except RosterWriteRejected as exc:
            code = (exc.data or {}).get("espn_error_code")
            if code == pickup_claims.DUPLICATE_CODE:
                # The same claim is in already, put in on ESPN or by an attempt whose answer was lost: it is this pickup's
                followed = await ScheduledPickupService._follow_claim(row, now, (add, drop), state, league_info, slots,
                                                                      adapter, team_name=team_name)
                if followed is not NO_CLAIM:
                    return followed
            if code == ROSTER_FULL_CODE:
                return await settle(row, now, SKIPPED, "roster_full", detail=exc.message, team_name=team_name)
            if is_limit_refusal(code, exc.message):
                # ESPN's code for this is unconfirmed: log it, so the first real one can be pinned down.
                log.info("scheduled_pickup_limit_refused", pickup_id=row.id, team_id=row.team_id, code=code,
                         message=exc.message)
                decision = on_limit_refusal(state.acquisitions, period=period, day=day, nba_date=nba_date)
                if decision.action == "defer":
                    row.audit_id = None     # ESPN refused it: nothing landed, so the retry may send
                    return await defer(row, now, "acquisition_limit", at=decision.at, detail=exc.message,
                                       team_name=team_name)
                return await settle(row, now, SKIPPED, "acquisition_limit", detail=exc.message, team_name=team_name)
            if code == POSITION_LIMIT_CODE or period >= day:
                log.info("scheduled_pickup_espn_rejected", pickup_id=row.id, team_id=row.team_id, code=code)
                return await settle(row, now, FAILED, "espn_rejected", detail=exc.message, team_name=team_name)
            # The day before: ESPN refused what the pre-checks let through (a lock it does apply to
            # swaps, a code not met yet). Nothing landed, so the rollover into D gets one more try.
            log.info("scheduled_pickup_espn_rejected_retry", pickup_id=row.id, team_id=row.team_id, code=code,
                     message=exc.message)
            row.audit_id = None
            return await defer(row, now, "espn_rejected", at=rollover_at(nba_date), detail=exc.message,
                               team_name=team_name)
        except ProviderAuthError:
            return await settle(row, now, FAILED, "auth_expired", team_name=team_name)
        except RosterWriteUnavailable as exc:
            if never_sent(exc.__cause__):
                row.audit_id = None     # the writer was never reached: the retry may send
            # Otherwise the write may have reached ESPN: it keeps its mark, and the retry only reads the board.
            return await defer(row, now, "writer_unavailable", after=WRITER_RETRY, detail=exc.message,
                               team_name=team_name)

        log.info("scheduled_pickup_executed", pickup_id=row.id, team_id=row.team_id, add=add, drop=drop,
                 day=day, period=period, verified=verified, audit_id=audit_id, note=note)
        seated = await ScheduledPickupService._seat_on_day(row, now, league_info, slots, adapter,
                                                           period=period, preferred=preferred)
        return await settle(row, now, EXECUTED, note if note else (None if verified else "unverified"),
                            audit_id=audit_id, seated=seated, verified=verified, team_name=team_name)

    # ---- a waiver claim ----

    @staticmethod
    async def _claim_is_in(row, now: datetime, claims: Claims, add: int, drop: Optional[int], *,
                           team_name: str) -> Optional[PickupResult]:
        """ESPN took the claim: the row waits for the run, with the claim's id. Without one, the next attempt comes soon and
        finds the claim by its players."""
        waiting = claims.waiting(None, add, drop)
        row.claim_id = waiting.id if waiting is not None else None
        log.info("scheduled_pickup_claimed", pickup_id=row.id, team_id=row.team_id, add=add, drop=drop,
                 day=row.scoring_period_id, claim_id=row.claim_id)
        return await ScheduledPickupService._defer(
            row, now, pickup_claims.CLAIM_IN, team_name=team_name,
            at=pickup_claims.next_look(row.nba_date, waiting.runs_at, now) if waiting is not None else None)

    @staticmethod
    async def _claim_stands(row, claim: tuple[int, Optional[int]], state: LineupState, league_info, adapter
                            ) -> pickup_claims.Standing:
        """How the claim on a row stands at ESPN. `claim`: whom it adds and drops. Raises when ESPN can't be read."""
        add, drop = claim
        period, day = state.scoring_period_id, row.scoring_period_id
        # ESPN files how it ran a claim under the day that began with the run, and one that was taken back under the day on
        # which it was: the evening before, as often as not
        of_days = (day, day - 1) if period is not None and period >= day else (None,)
        for of_day in of_days:
            claims = await adapter.waiver_claims(league_info, state, scoring_period_id=of_day)
            stands = pickup_claims.standing(claims, state, claim_id=row.claim_id, add=add, drop=drop,
                                            meant_to_drop=row.drop_player_id)
            if stands.how != "unseen":
                break
        return stands

    @staticmethod
    async def _follow_claim(row, now: datetime, claim: tuple[int, Optional[int]], state: LineupState, league_info, slots,
                            adapter, *, team_name: str) -> Union[PickupResult, None, NoClaim]:
        """What became of the waiver claim on a row: it waits still, or the row is settled by how it ended. `claim`: whom it
        adds and drops. NO_CLAIM when none is in, so the write is off the row and this attempt goes on as if it had never
        gone out: ESPN never had it, or the player it drops was protected since and it is taken back here."""
        add, drop = claim
        settle, defer = ScheduledPickupService._settle, ScheduledPickupService._defer
        period, day = state.scoring_period_id, row.scoring_period_id
        try:
            stands = await ScheduledPickupService._claim_stands(row, claim, state, league_info, adapter)
        except Exception as exc:
            return await defer(row, now, "provider_error", detail=str(exc)[:300], team_name=team_name)
        was_in, row.claim_id = row.claim_id is not None, stands.claim_id
        if stands.how in ("waits", "won"):
            await run_db("pickup.claim_taken", _claim_taken, row.audit_id)
        if stands.how == "waits":
            try:
                protected = drop is not None and drop in await roster_protection.ids(row.team_id)
            except Exception as exc:
                return await defer(row, now, "protections_unread", detail=str(exc)[:300], team_name=team_name)
            if not protected:
                return await defer(row, now, pickup_claims.CLAIM_IN, team_name=team_name,
                                   at=pickup_claims.next_look(row.nba_date, stands.runs_at, now))
            # Protecting him took it back (services/moves/roster_protection.py), and ESPN didn't answer, or this pickup was
            # being made just then. Won, it would drop him whatever Court Vision says by then
            try:
                how = await ScheduledPickupService._claim_back(row)
            except Exception as exc:
                log.warning("scheduled_pickup_claim_kept", pickup_id=row.id, team_id=row.team_id, claim_id=row.claim_id,
                            error=f"{type(exc).__name__}: {exc}")
                how = "claim_kept"
            if how != "cancelled":
                return await defer(row, now, pickup_claims.CLAIM_IN, team_name=team_name)
            return await ScheduledPickupService._without_claim(row, now, "taken_back")
        if stands.how == "won":
            # He is on the roster since ESPN's run, as after an add of ours: what Dime hears about follows it
            await Transaction(add, drop).settled(row.team_id, state)
            seated = Seated()
            if state.can_write and period is not None and period <= day:
                seated = await ScheduledPickupService._seat_on_day(row, now, league_info, slots, adapter,
                                                                   period=period, preferred=None)
            return await settle(row, now, EXECUTED, stands.reason, seated=seated, team_name=team_name,
                                verified=drop is None or drop not in {p.player_id for p in state.players})
        if stands.how == "lost":
            await run_db("pickup.claim_over", _claim_over, row.audit_id, stands.says or stands.reason)
            status = FAILED if stands.reason == pickup_claims.CLAIM_FAILED else SKIPPED
            return await settle(row, now, status, stands.reason, team_name=team_name, waited_for=stands.says,
                                detail=f"ESPN ran the claim and said {stands.says}" if stands.says else None)
        if was_in and not pickup_claims.is_gone(row.nba_date, now):
            return await defer(row, now, pickup_claims.CLAIM_UNSEEN, team_name=team_name,
                               at=pickup_claims.next_look(row.nba_date, None, now))
        log.warning("scheduled_pickup_claim_unseen", pickup_id=row.id, team_id=row.team_id, claim_id=row.claim_id)
        if was_in:
            await run_db("pickup.claim_over", _claim_over, row.audit_id, pickup_claims.CLAIM_UNSEEN)
            return await settle(row, now, FAILED, pickup_claims.CLAIM_UNSEEN, team_name=team_name)
        return await ScheduledPickupService._without_claim(row, now, pickup_claims.CLAIM_UNSEEN)

    @staticmethod
    async def _without_claim(row, now: datetime, why: str) -> Optional[NoClaim]:
        """No claim of the row's is at ESPN: the write comes off it, and the attempt may send. None when the row is no longer
        this attempt's."""
        await run_db("pickup.claim_over", _claim_over, row.audit_id, why)
        if not await run_db("pickup.unmark", _unmark, row.id, row.attempts, now):
            return None
        row.audit_id = row.claim_id = None
        return NO_CLAIM

    @staticmethod
    async def _goes_alone(row, state: LineupState) -> bool:
        """Whether the add may go without its drop: into an open seat, and never for a swap the user approved
        on their ask, which is made as they read it or not at all."""
        if not has_open_seat(state):
            return False
        from services.dime import acting
        return not getattr(row, "made_by_autopilot", False) or not await acting.approved_as_is(row.id)

    @staticmethod
    async def _holder_slot_on_day(row, league_info, slots, adapter, holder: Optional[LineupPlayer],
                                  period: int) -> Optional[int]:
        if holder is None:
            return None
        if row.scoring_period_id == period:
            return holder.lineup_slot_id
        try:
            board = await adapter.read_lineup(row.team_id, league_info, fallback_slot_counts=slots,
                                              scoring_period_id=row.scoring_period_id)
        except Exception as exc:
            log.warning("scheduled_pickup_day_board_unavailable", pickup_id=row.id, error=str(exc))
            return None
        return next((p.lineup_slot_id for p in board.players if p.player_id == holder.player_id), None)

    @staticmethod
    async def _confirm_sent(row, now: datetime, state: LineupState, league_info, slots, adapter, *,
                            team_name: str) -> Optional[PickupResult]:
        """Settle a row whose write went out on an earlier attempt, from the boards alone — never by
        sending again, since a write that got no answer may still have reached ESPN. Before day D that
        is D's board as well as today's: a swap ESPN took after today's first tip leaves today's roster
        as it was and shows only on D's. The player on either: executed, and seated on day D unless D
        has passed (or the board is read-only). On neither: the write never landed — failed
        `interrupted`, and the user makes the move by hand. D's board unreadable: the mark stays, and
        the next attempt reads again."""
        period = state.scoring_period_id
        on_board = on_day = {p.player_id for p in state.players}
        if period is not None and period < row.scoring_period_id:
            try:
                board = await adapter.read_lineup(row.team_id, league_info, fallback_slot_counts=slots,
                                                  scoring_period_id=row.scoring_period_id)
            except Exception as exc:
                return await ScheduledPickupService._defer(row, now, "provider_error", detail=str(exc)[:300],
                                                           team_name=team_name)
            on_day = {p.player_id for p in board.players}
        if row.add_player_id not in on_board | on_day:
            return await ScheduledPickupService._settle(
                row, now, FAILED, "interrupted", team_name=team_name,
                detail="A write for this pickup went out with no answer recorded, and the roster does not "
                       "show it; it is not sent again")
        seated = Seated()
        if state.can_write and period is not None and period <= row.scoring_period_id:
            seated = await ScheduledPickupService._seat_on_day(row, now, league_info, slots, adapter,
                                                               period=period, preferred=None)
        dropped = row.drop_player_id is None or row.drop_player_id not in on_day
        return await ScheduledPickupService._settle(row, now, EXECUTED, "already_rostered", seated=seated,
                                                    verified=dropped, team_name=team_name)

    @staticmethod
    async def _seat_on_day(row, now: datetime, league_info, slots, adapter, *, period: int,
                           preferred: Optional[int]) -> Seated:
        """Move the new player from the bench into an active slot for day D: an open one, or for a
        stream lane's pickup, and one its owner asked it for, an idle starter's (`_start_for_idle`).
        Best effort: every failure is a note on the row, never a change to the pickup's outcome."""
        day = row.scoring_period_id
        try:
            board = await adapter.read_lineup(row.team_id, league_info, fallback_slot_counts=slots,
                                              scoring_period_id=day if day > period else None)
            if board.scoring_period_id is not None and board.scoring_period_id != day:
                return Seated(note="seat:day_passed")                    # ESPN's day turned since the add
            if board.future:
                board = without_locks(board)
            me = next((p for p in board.players if p.player_id == row.add_player_id), None)
            if me is None:
                return Seated(note="seat:not_on_board")
            if me.lineup_slot_id != BENCH_SLOT_ID:
                return Seated(slot_id=me.lineup_slot_id)                 # ESPN seated him itself
            target = pick_seat(board, me, preferred)
            if target is not None:
                moves = [Move(me.player_id, BENCH_SLOT_ID, target, role="start")]
                errors = validate_moves(planner_players(board), slot_counts_of(board), moves)
                if errors:
                    return Seated(note=f"seat:{errors[0].code}")
            else:
                moves = await ScheduledPickupService._start_for_idle(row, now, league_info, board)
                target = next((m.to_slot_id for m in moves if m.player_id == me.player_id), None)
                if target is None:
                    return Seated(note="seat:no_open_slot")
            _, verified, audit_id = await move_door.send(
                SlotMoves(moves), By(row.user_id, row.team_id, league_info, slots, _audit_source(row)), board)
            log.info("scheduled_pickup_seated", pickup_id=row.id, team_id=row.team_id, slot=target,
                     day=day, future=board.future, verified=verified, audit_id=audit_id,
                     benched=[m.player_id for m in moves if m.to_slot_id == BENCH_SLOT_ID])
            return Seated(lineup_audit_id=audit_id, slot_id=target, note=None if verified else "seat:unverified")
        except AppError as exc:
            log.warning("scheduled_pickup_seat_refused", pickup_id=row.id, code=exc.error_code, error=exc.message)
            return Seated(note=f"seat:{exc.error_code}: {exc.message}"[:300])
        except Exception as exc:
            log.warning("scheduled_pickup_seat_failed", pickup_id=row.id, error=str(exc))
            return Seated(note=f"seat:error: {exc}"[:300])

    @staticmethod
    async def _start_for_idle(row, now: datetime, league_info: LeagueInfo, board: LineupState) -> list[Move]:
        """The moves that start a pickup on day D's full lineup: he comes off the bench, a starter who
        doesn't play sits, and others shift only to make that fit. Nobody else is moved: auto-lineup, or
        the owner, sets the rest nearer the tip, when more is known. None when the day's best fill leaves
        him on the bench. ESPN carries a day's lineup into the days after it, so somebody has to put the
        starter who sat back for his own next game. A stream lane's pickup starts where auto-lineup does
        that, and one the owner scheduled where they said so (`start_over_idle`, the box on the desk's
        tray, which says who sits): then only a starter with no game may, unless auto-lineup is on and
        its time has come. One that Dime scheduled by itself showed the owner nothing, so it goes as a
        lane's does. Any other joins the bench. Raises when the features service can't plan."""
        from services.moves import pre_game# here: it reads this module's clock

        asked, lane = bool(getattr(row, "start_over_idle", False)), getattr(row, "lane_id", None) is not None
        if not (asked or lane):
            return []
        on = await run_db("pickup.automation", _automation, row.user_id, row.team_id)
        if not (on.auto_lineup or (asked and not getattr(row, "made_by_autopilot", False))):
            return []
        context = {"team_id": row.team_id, "caller": "lane_pickup" if lane else "pickup"}
        window = (pre_game.windows(on, row.deadline_at).get(pre_game.LINEUP)
                  if on.auto_lineup and row.deadline_at else None)
        if board.future or (window is not None and now < window.opens):
            board, verdicts = without_tags(board), None        # auto-lineup is still to come, with the day's own
        else:
            verdicts = await board_verdicts(board, row.nba_date, context=context)
            if not on.auto_lineup:
                board, verdicts = starters_stand(board, verdicts)
        planned = await day_plan.plan(board, league_info, day=row.nba_date, verdicts=verdicts,
                                      reaction=row.add_player_id, reaction_on="verdicts", context=context)
        assert planned.reaction is not None
        return list(planned.reaction.moves)

    # ---- settling ----

    @staticmethod
    def _result(row, outcome: str, reason: Optional[str], *, detail: Optional[str] = None,
                audit_id: Optional[int] = None, seated_slot: Optional[str] = None,
                verified: Optional[bool] = None, next_attempt_at: Optional[datetime] = None,
                team_name: str = "", lane: Optional[PickupLane] = None) -> PickupResult:
        return PickupResult(
            pickup_id=row.id, team_id=row.team_id, user_id=row.user_id, team_name=team_name,
            outcome=outcome, reason=reason, detail=detail,
            add=_player(row.add_player_id, row.add_name, row.add_team),
            drop=_player(row.drop_player_id, row.drop_name, row.drop_team),
            nba_date=row.nba_date, scoring_period_id=row.scoring_period_id,
            seated_slot=seated_slot, verified=verified, audit_id=audit_id, next_attempt_at=next_attempt_at,
            lane_id=getattr(row, "lane_id", None), lane=lane,
        )

    @staticmethod
    async def _settle(row, now: datetime, status: str, reason: Optional[str], *, detail: Optional[str] = None,
                      audit_id: Optional[int] = None, seated: Optional[Seated] = None,
                      verified: Optional[bool] = None, team_name: str = "",
                      waited_for: Optional[str] = None) -> Optional[PickupResult]:
        """None when the row is no longer this attempt's: nothing is changed or reported. A write
        that went out keeps its audit id on the row whatever the outcome. `waited_for`: the reason
        it was last put off for, when it ran out of time or attempts."""
        seated = seated or Seated()
        audit_id = audit_id if audit_id is not None else row.audit_id
        if seated.note:
            detail = f"{detail}; {seated.note}" if detail else seated.note
        if not await run_db("pickup.settle", _settle_row, row.id, row.attempts, now, status=status, reason=reason,
                            detail=detail, audit_id=audit_id, claim_id=getattr(row, "claim_id", None),
                            lineup_audit_id=seated.lineup_audit_id,
                            seated_slot_id=seated.slot_id, executed_at=now if status == EXECUTED else None):
            log.warning("scheduled_pickup_claim_lost", pickup_id=row.id, team_id=row.team_id, step="settle",
                        status=status, reason=reason)
            return None
        log.info("scheduled_pickup_settled", pickup_id=row.id, team_id=row.team_id, status=status, reason=reason,
                 seated_slot=seated.slot_id, attempts=row.attempts)
        _record(row, now, status, reason, waited_for)
        lane = None
        if getattr(row, "lane_id", None):
            from services.moves.stream_lane_service import StreamLaneService
            lane = await StreamLaneService.note_pickup_settled(row, status, reason, detail, now)
        return ScheduledPickupService._result(row, status, reason, detail=detail, audit_id=audit_id,
                                              seated_slot=_slot_name(seated.slot_id), verified=verified,
                                              team_name=team_name, lane=lane)

    @staticmethod
    async def _defer(row, now: datetime, reason: str, *, after: Optional[timedelta] = None,
                     at: Optional[datetime] = None, detail: Optional[str] = None,
                     team_name: str = "") -> Optional[PickupResult]:
        """Keep the row pending and try again at `at`, or after `after` (default RETRY) — unless
        that is past the deadline or the attempt budget, which settles it instead. A row whose
        write is out, or whose waiver claim is in, keeps its mark, is retried no sooner than the lease its send renewed, is not
        expired by the deadline, and gets one attempt past the budget: the retry only reads the
        board, and D's first tip-off does not change whether the write landed. One whose claim is in
        isn't bound by the budget until ESPN must have run it. None when the row
        is no longer this attempt's."""
        when = max(at, now + RETRY) if at is not None else now + (after or RETRY)
        in_flight = row.audit_id is not None
        if in_flight and row.next_attempt_at is not None:
            when = max(when, row.next_attempt_at)
        if not in_flight and row.deadline_at is not None and when >= row.deadline_at:
            return await ScheduledPickupService._settle(row, now, EXPIRED, "deadline", detail=f"{reason}: {detail}" if detail else reason,
                                                        team_name=team_name, waited_for=reason)
        if row.attempts >= MAX_ATTEMPTS + (1 if in_flight else 0) and pickup_claims.may_give_up(row, reason, now):
            return await ScheduledPickupService._settle(row, now, FAILED, "max_attempts", detail=f"{reason}: {detail}" if detail else reason,
                                                        team_name=team_name, waited_for=reason)
        if not await run_db("pickup.defer", _defer_row, row.id, row.attempts, now, when, reason, detail,
                            row.audit_id, getattr(row, "claim_id", None)):
            log.warning("scheduled_pickup_claim_lost", pickup_id=row.id, team_id=row.team_id, step="defer",
                        reason=reason)
            return None
        log.info("scheduled_pickup_deferred", pickup_id=row.id, team_id=row.team_id, reason=reason,
                 next_attempt_at=when.isoformat(), attempts=row.attempts)
        return ScheduledPickupService._result(row, DEFERRED, reason, detail=detail, next_attempt_at=when,
                                              team_name=team_name)
