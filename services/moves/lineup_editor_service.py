"""
Lineup edits: read the board, validate or plan moves, and send them through the
door every roster move goes through (services/moves/move_door.py).

    read_state    GET  /teams/{id}/lineup         the editor's board
    plan_today    GET  /teams/{id}/lineup/plan    fill-only suggestion (never writes), with Dime's holds
    send_days     POST /teams/{id}/lineups        the user's own lineups, for one day or several
                                                  (an AI desk lineup chip sends through it too,
                                                  with `proposal_id`)
    apply_manual  POST /teams/{id}/lineup/moves   one day's moves on the board they were chosen on:
                                                  Dime's own and the terminal's. The route goes
                                                  once the website sends with the one above
    evaluate      POST /jobs/lineup/evaluate      the alerts pipeline: plan, and
                                                  apply it for auto-lineup users

Every fill reads the team's holds (services/moves/steering.py): a player Dime pinned stays
where he is, and one it expects to miss counts as out. The user's own moves never do.

Business failures raise the `Roster*` errors below and the door's (rendered by the global
handlers with real statuses — see core/responses.ERROR_CODE_STATUS); `evaluate`
catches them and reports an outcome instead, because the pipeline needs a
row per team, not an exception.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional, Sequence

from cv_core.errors import (
    AppError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    ProviderAuthError,
)
from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport, sport_of
from core.settings import settings
from db.base import run_db
from schemas.common import ApiStatus, LeagueInfo
from schemas.lineup_editor import (
    ApplyLineupMovesData,
    ApplyLineupMovesReq,
    ApplyLineupMovesResp,
    DayRefusal,
    DaySent,
    LineupDayReq,
    LineupEvaluateReq,
    LineupEvaluationData,
    LineupEvaluationResp,
    LineupMoveResult,
    LineupPlanData,
    LineupPlanResp,
    LineupState,
    LineupStateResp,
    LineupUnfilled,
    MoveErrorResp,
    SendLineupsData,
    SendLineupsReq,
    SendLineupsResp,
)
from services.moves import move_door, steering
from services.leagues.lineup_planner import Move, Plan, PlannerPlayer, apply_moves, validate_moves
from services.leagues.lineup_read_service import LineupReadService  # noqa: F401  (tests stand in for its read here)
from services.moves.move_door import (
    By,
    RosterWriteBlocked,
    RosterWritePartial,
    RosterWriteRejected,
    RosterWriteUnavailable,
    RosterWriteUnknown,
    Sent,
    SlotMoves,
)
from services.moves.next_day import day_label, ir_waits, next_day_period
from services.leagues.providers import get_provider_adapter, provider_name, unavailable_message

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("lineup_editor")

# How long into a send of several days another day may still begin. One that gets no answer can take 50 s by itself (a read of the
# board, the writer's 30, and the look of services/leagues/write_readback.py), and the website waits 90 for them all
BEGIN_WITHIN_S = 40.0

# ------------------------------- errors ------------------------------- #


class RosterWriteDisabled(AuthorizationError):
    error_code = "ROSTER_WRITE_DISABLED"
    default_message = "Lineup changes from Court Vision are switched off right now"


class RosterStale(ConflictError):
    error_code = "ROSTER_STALE"
    default_message = "Your lineup changed since this page loaded — review the refreshed roster"


class RosterMoveInvalid(AppError):
    status_code = 422
    api_status = ApiStatus.VALIDATION_ERROR
    error_code = "ROSTER_MOVE_INVALID"
    default_message = "Those moves are not allowed"
    log_level = "info"


# ------------------------------- shapes ------------------------------- #


def _slot_name(slot_id: int, sport: Sport = NBA) -> str:
    return sport.slot_names.get(slot_id) or str(slot_id)


# Our verdict (nba.player_availability) as the planner's status word; `unknown` keeps ESPN's
VERDICT_STATUS: dict[str, str] = {
    "out": "OUT", "doubtful": "DOUBTFUL", "questionable": "QUESTIONABLE", "day_to_day": "DAY_TO_DAY",
    "probable": "PROBABLE", "available": "ACTIVE",
}


def planner_players(state: LineupState,
                    verdicts: Optional[dict[int, tuple[str, Optional[str]]]] = None) -> list[PlannerPlayer]:
    """The board as planner players. `verdicts` (NBA id -> (verdict, previous verdict)) puts our
    availability verdict in place of ESPN's status for the players it names."""
    out: list[PlannerPlayer] = []
    sport = sport_of(state)
    for p in state.players:
        note = None
        if p.has_game_today:
            when = _clock(p.game_time_et)
            note = f"{p.opponent or 'game'}{' · ' + when if when else ''}"
        status, previous = p.injury_status, None
        verdict = (verdicts or {}).get(p.nba_player_id) if p.nba_player_id is not None else None
        if verdict is not None and verdict[0] in VERDICT_STATUS:
            status, previous = VERDICT_STATUS[verdict[0]], VERDICT_STATUS.get(verdict[1] or "")
        out.append(PlannerPlayer(
            player_id=p.player_id, name=p.name, slot_id=p.lineup_slot_id,
            eligible_slot_ids=frozenset(p.eligible_slot_ids), has_game=p.has_game_today,
            injury_status=status, locked=p.locked, value=p.avg_points, game_note=note,
            injured=p.injured, previous_status=previous, sport=sport,
        ))
    return out


def _clock(hhmm: Optional[str]) -> Optional[str]:
    if not hhmm:
        return None
    try:
        return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")
    except ValueError:
        return hhmm


def slot_counts_of(state: LineupState) -> dict[int, int]:
    return {int(k): int(v) for k, v in state.slot_counts.items()}


def move_results(moves: list[Move], state: LineupState) -> list[LineupMoveResult]:
    names = {p.player_id: p.name for p in state.players}
    return [LineupMoveResult(
        player_id=m.player_id, name=names.get(m.player_id, str(m.player_id)),
        from_slot_id=m.from_slot_id, from_slot=_slot_name(m.from_slot_id, sport_of(state)),
        to_slot_id=m.to_slot_id, to_slot=_slot_name(m.to_slot_id, sport_of(state)),
        role=m.role, note=m.note,
    ) for m in moves]


def unfilled_results(plan: Plan, sport: Sport = NBA) -> list[LineupUnfilled]:
    return [LineupUnfilled(player_id=u.player_id, name=u.name, slot=_slot_name(u.slot_id, sport), reason=u.reason)
            for u in plan.unfilled]


# ------------------------------- DB (run in the executor) ------------------------------- #


def _auto_counted_today(team_id: int, nba_date: date) -> bool:
    from db.models.roster_moves import COUNTED_AUTO_STATUSES, RosterMove
    return (RosterMove.select()
            .where((RosterMove.team == team_id) & (RosterMove.nba_date == nba_date)
                   & (RosterMove.source == "auto") & (RosterMove.status.in_(COUNTED_AUTO_STATUSES)))
            .exists())


def _load_team_for_job(team_id: int, user_id: int) -> tuple[LeagueInfo, dict[str, int]]:
    """League info WITH credentials plus the synced roster slots, for a token-authed job."""
    from cv_core.db.models.teams import Team
    from services.leagues.team_service import TeamService
    team = Team.get_or_none((Team.team_id == team_id) & (Team.user_id == user_id))
    if team is None:
        raise NotFoundError("TEAM_NOT_FOUND", "Team not found")
    league_info = TeamService.deserialize_league_info(json.loads(team.league_info), team)
    league = team.league if team.league_id is not None else None
    return league_info, dict(getattr(league, "roster_slots", None) or {})


# ------------------------------- what a write asks first ------------------------------- #


def _writes_lineups(league_info: LeagueInfo):
    """The league's adapter. Raises when lineups can't be sent to it from here."""
    if not settings.roster_writes_enabled:
        raise RosterWriteDisabled()
    adapter = get_provider_adapter(league_info.provider)
    if not adapter.capabilities(league_info).lineup_write:
        if (sport := sport_of(league_info)) is not NBA:
            raise RosterWriteBlocked(message=f"Lineup changes aren't there for {sport.name.lower()} yet.",
                                     data={"reason": "sport_not_supported"})
        raise RosterWriteBlocked(message=unavailable_message("lineup_changes", league_info.provider),
                                 data={"reason": "provider_not_supported"})
    return adapter


async def _as_shown(adapter, team_id: int, league_info: LeagueInfo, state: LineupState, period: int,
                    version: Optional[str]) -> None:
    """Raises unless the board can be written, is the day's, and is the one the page showed (`version`; None: any)."""
    if not state.can_write:
        raise RosterWriteBlocked(data={"reason": state.write_blocked_reason})
    if state.scoring_period_id != period or version not in (None, state.roster_version):
        fresh = await adapter.add_lineup_values(team_id, league_info, state)
        raise RosterStale(data={"lineup": fresh.model_dump(mode="json")})


def _short_of_a_place(exc: Exception) -> bool:
    """Refused only for want of a place, which a player still to be dropped may be holding."""
    errors = (exc.data or {}).get("errors") if isinstance(exc, RosterMoveInvalid) else None
    return bool(errors) and all(e["code"] in ("CAPACITY", "ROSTER_FULL") for e in errors)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _of_ir(moves: Sequence[Move], state: LineupState) -> list[Move]:
    ir = sport_of(state).ir_slot_id
    return [m for m in moves if ir in (m.from_slot_id, m.to_slot_id)]


def _ir_not_yet(state: LineupState) -> list[MoveErrorResp]:
    return [MoveErrorResp(player_id=None, code="IR_NOT_YET", message=ir_waits(state))]


def move_errors(state: LineupState, moves: Sequence[Move], now: datetime) -> list[MoveErrorResp]:
    """Why the moves can't be made on the day's board, as far as that board says. Whether ESPN takes tomorrow's moves to and
    from IR yet, today's board says (`LineupEditorService._write`)."""
    players, of_ir = planner_players(state), _of_ir(moves, state)
    if state.future and of_ir and (state.scoring_period_id or 0) - (state.current_scoring_period_id or 0) > 1:
        return _ir_not_yet(state)
    if not state.future and of_ir and next_day_period(state, now) is not None:
        # They count from tomorrow, so tonight's game holds nobody back who goes to IR, or comes off it to the bench
        sport = sport_of(state)
        free = {m.player_id for m in of_ir if m.to_slot_id in (sport.ir_slot_id, sport.bench_slot_id)}
        players = [replace(p, locked=False) if p.player_id in free else p for p in players]
    return [MoveErrorResp(player_id=e.player_id, code=e.code, message=e.message)
            for e in validate_moves(players, slot_counts_of(state), moves)]


def _tomorrow(state: LineupState) -> date:
    return date.fromisoformat(state.nba_date or "") + timedelta(days=1)


def _seats_kept(players: list[PlannerPlayer], slot_counts: dict[int, int], moves: list[Move], of_ir: list[Move],
                state: LineupState) -> list[MoveErrorResp]:
    """The moves to IR that count from tomorrow while somebody else is sent into the seat tonight. ESPN refuses the lot of
    them, for too many players in that slot."""
    tonight = Counter(p.slot_id for p in apply_moves(players, [m for m in moves if m not in of_ir]))
    names = {p.player_id: p.name for p in players}
    return [MoveErrorResp(player_id=m.player_id, code="IR_FROM_TOMORROW", message=(
                f"Today's games have started, so {names[m.player_id]} goes to IR from {day_label(_tomorrow(state))} and has "
                f"the {_slot_name(m.from_slot_id, sport_of(state))} seat until then: bench him first"))
            for m in of_ir if m.from_slot_id in sport_of(state).active_slot_ids
            and tonight[m.from_slot_id] > slot_counts.get(m.from_slot_id, 0)]


def _refusal(exc: Exception) -> DayRefusal:
    err = exc if isinstance(exc, AppError) else AppError()
    return DayRefusal(status_code=err.status_code, code=err.error_code, message=err.message, data=err.data)


# ------------------------------- service ------------------------------- #


class LineupEditorService:

    # ---- reads ----

    @staticmethod
    async def read_state(team, league_info: LeagueInfo, scoring_period_id: Optional[int] = None, *,
                         league_now: Optional[LeagueNow] = None) -> LineupStateResp:
        """`league_now`: the league from our own copy (services/leagues/league_reader.py), for a caller that has read it."""
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).lineup_read:
            return LineupStateResp(status=ApiStatus.SUCCESS,
                                   message=unavailable_message("lineup_editing", league_info.provider), data=None)
        state = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team),
                                          scoring_period_id=scoring_period_id, league_now=league_now)
        return LineupStateResp(status=ApiStatus.SUCCESS, message="Lineup fetched", data=state)

    @staticmethod
    async def plan_today(team, league_info: LeagueInfo, *, league_now: Optional[LeagueNow] = None) -> LineupPlanResp:
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).lineup_read:
            return LineupPlanResp(status=ApiStatus.SUCCESS,
                                  message=unavailable_message("lineup_editing", league_info.provider), data=None)
        state = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team),
                                          league_now=league_now)
        plan = await steering.team_fill(team.team_id, state, league_info,   # the fill, with Dime's pins and overrides
                                        caller="optimize_today")
        return LineupPlanResp(status=ApiStatus.SUCCESS, message=plan.summary, data=LineupPlanData(
            moves=move_results(list(plan.moves), state), unfilled=unfilled_results(plan, sport_of(state)), summary=plan.summary,
            scoring_period_id=state.scoring_period_id, nba_date=state.nba_date, roster_version=state.roster_version,
        ))

    # ---- manual write ----

    @staticmethod
    async def apply_manual(team, league_info: LeagueInfo, req: ApplyLineupMovesReq, *,
                           source: str = "manual") -> ApplyLineupMovesResp:
        """One day's moves, against the board they were chosen on. `source` is the audit row's: 'manual', or
        'autopilot' when Dime sends its own lineup chip (services/dime/acting.py), through every check made here."""
        adapter = _writes_lineups(league_info)
        state = await LineupEditorService._board_to_write(adapter, team.team_id, league_info,
                                                          req.expected_scoring_period_id, _roster_slots(team))
        await _as_shown(adapter, team.team_id, league_info, state, req.expected_scoring_period_id, req.roster_version)
        moves = [Move(m.player_id, m.from_slot_id, m.to_slot_id) for m in req.moves]
        made = await LineupEditorService._write(team, league_info, adapter, state, moves, source, req.proposal_id)
        return ApplyLineupMovesResp(
            status=ApiStatus.SUCCESS,
            message=f"{len(moves)} move(s) sent to {provider_name(league_info.provider)}"
                    + (f", IR counts from {day_label(made.ir_counts_from)}" if made.ir_counts_from else "")
                    + ("" if made.verified else " — not yet confirmed"),
            data=made,
        )

    @staticmethod
    async def send_days(team, league_info: LeagueInfo, req: SendLineupsReq) -> SendLineupsResp:
        """Several days' lineups, one after another, soonest first. ESPN carries an edit into the days after it, so a
        day's moves are worked out on the board ESPN has for it once the days before it are made.

        The first day that is refused ends the send: what was made stays made, and the answer says how each day went. No day
        begins after one that ESPN took and hasn't shown yet, since its own board may be the one from before that, nor in
        a send that has taken too long (BEGIN_WITHIN_S).
        Where nothing was made or left before it, it is refused as a write of one day is, with an error status."""
        adapter = _writes_lineups(league_info)
        days: list[DaySent] = []
        on_or_off_ir: set[int] = set()      # whom a day of this send has moved to or from IR
        started = time.monotonic()
        for ask in req.days:
            if days and days[-1].outcome in ("refused", "not_sent"):
                days.append(DaySent(scoring_period_id=ask.scoring_period_id, outcome="not_sent"))
                continue
            as_shown = not any(d.outcome == "sent" for d in days)
            try:
                if days and days[-1].outcome == "sent" and not days[-1].verified:
                    raise RosterWriteUnavailable(message="ESPN hasn't shown the lineup before this one yet, so we stopped "
                                                         "here. Send this again in a minute")
                if time.monotonic() - started > BEGIN_WITHIN_S:
                    raise RosterWriteUnavailable(message="ESPN is slow just now, so we stopped here. Send this again")
                days.append(await LineupEditorService._send_day(team, league_info, adapter, ask, as_shown, on_or_off_ir))
            except Exception as exc:
                left = req.leave_full_days and _short_of_a_place(exc)
                if not days and not left:
                    raise
                if not isinstance(exc, AppError):
                    log.exception("lineup_day_failed", team_id=team.team_id, scoring_period_id=ask.scoring_period_id)
                days.append(DaySent(scoring_period_id=ask.scoring_period_id, outcome="waits" if left else "refused",
                                       refusal=_refusal(exc)))
        count = Counter(d.outcome for d in days)
        log.info("lineups_sent", team_id=team.team_id, days=len(days), **count,
                 refusals=[d.refusal.code for d in days if d.refusal is not None])
        return SendLineupsResp(status=ApiStatus.SUCCESS, data=SendLineupsData(days=days),
                               message=f"{count['sent']} lineup(s) sent to {provider_name(league_info.provider)}")

    @staticmethod
    async def _send_day(team, league_info: LeagueInfo, adapter, ask: LineupDayReq, as_shown: bool,
                        on_or_off_ir: set[int]) -> DaySent:
        """One day of `send_days`: the moves the board still needs, or none when ESPN has it so."""
        state = await LineupEditorService._board_to_write(adapter, team.team_id, league_info, ask.scoring_period_id,
                                                          _roster_slots(team))
        here = {p.player_id: p.lineup_slot_id for p in state.players}
        # A player named who has left the roster is left out, except of a chip, which goes as it shows or not at all:
        # `validate_moves` names him
        moves = [Move(s.player_id, here.get(s.player_id, sport_of(state).bench_slot_id), s.to_slot_id) for s in ask.slots
                 if (s.player_id in here or ask.proposal_id is not None) and here.get(s.player_id) != s.to_slot_id]
        # A move to or from IR reaches every later day, those with a lineup of their own too: a whole lineup worked out for
        # one of them before that move doesn't take it back
        ir = sport_of(state).ir_slot_id
        moves = [m for m in moves if m.player_id not in on_or_off_ir or ir not in (m.from_slot_id, m.to_slot_id)]
        if not moves and state.scoring_period_id == ask.scoring_period_id:
            await LineupEditorService._as_the_chip(team, state, moves, ask.proposal_id)
            return DaySent(scoring_period_id=ask.scoring_period_id, outcome="had_it")
        await _as_shown(adapter, team.team_id, league_info, state, ask.scoring_period_id,
                        ask.roster_version if as_shown else None)
        made = await LineupEditorService._write(team, league_info, adapter, state, moves, "manual", ask.proposal_id)
        on_or_off_ir.update(m.player_id for m in _of_ir(moves, state))
        return DaySent(scoring_period_id=ask.scoring_period_id, outcome="sent", lineup=made.lineup,
                       verified=made.verified, ir_counts_from=made.ir_counts_from)

    @staticmethod
    async def _write(team, league_info: LeagueInfo, adapter, state: LineupState, moves: list[Move], source: str,
                     proposal_id: Optional[int]) -> ApplyLineupMovesData:
        """The moves checked against the day's board and sent through the door."""
        of_ir, errors = _of_ir(moves, state), move_errors(state, moves, _now())
        # Once today's games have started, a move to or from IR is tomorrow's, whichever of the two boards it was made on. On
        # tomorrow's it can't be made before
        today, next_day = state, None
        if of_ir and not errors:
            if state.future:
                today = await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team),
                                                  with_values=False)
            next_day = next_day_period(today, _now())
            if state.future and next_day != state.scoring_period_id:
                errors = _ir_not_yet(state)
            elif not state.future and next_day is not None:
                errors = _seats_kept(planner_players(state), slot_counts_of(state), moves, of_ir, state)
        if errors:
            raise RosterMoveInvalid(data={"errors": [e.model_dump() for e in errors]})

        await LineupEditorService._as_the_chip(team, state, moves, proposal_id)
        by = By(team.user_id, team.team_id, league_info, _roster_slots(team), source)
        ir_counts_from: Optional[str] = None
        if today is not state:
            fresh, verified, audit_id = await LineupEditorService._send_ahead(by, today, state, moves, of_ir)
        else:
            later = of_ir if next_day is not None else []
            fresh, verified, audit_id = await move_door.send(SlotMoves(moves, later=later, later_day=next_day), by, state)
            if later:
                if len(later) == len(moves):        # looked for on tomorrow's board, and the page shows today's
                    fresh = await LineupEditorService._today_again(team, league_info, adapter, state)
                slots = {p.player_id: p.lineup_slot_id for p in fresh.players}
                missing = [m for m in moves if slots.get(m.player_id) != m.to_slot_id]
                if not missing:
                    verified = True                 # sent right at the tip, and ESPN took it all for today
                elif any(m in later for m in missing):
                    ir_counts_from = _tomorrow(state).isoformat()
        if fresh is state:
            # The verify read failed, so the board handed back is the one read before the
            # write, without values; it goes out as a full read would have returned it.
            fresh = await adapter.add_lineup_values(team.team_id, league_info, state)
        if proposal_id is not None:
            from services.dime import proposals
            await proposals.mark_sent(proposal_id, audit_id=audit_id)
            # Dime benched them on purpose: auto-lineup's fill leaves the ones who play that day benched
            await steering.pin_benched(proposal_id, state, by="dime" if source == "autopilot" else "user")
        return ApplyLineupMovesData(lineup=fresh, applied_moves=_describe(moves, state), verified=verified,
                                    ir_counts_from=ir_counts_from, audit_id=audit_id)

    @staticmethod
    async def _send_ahead(by: By, today: LineupState, state: LineupState, moves: list[Move], of_ir: list[Move]) -> Sent:
        """Tomorrow's moves (`state` is its board), some of them to or from IR, once today's games have started. ESPN takes
        those as today's only and counts them from tomorrow (services/moves/next_day.py). So they go out first and
        together, since a full roster has no place for one half of a swap. What tomorrow's board then still needs follows
        as its own lineup: the other moves, and who came off IR where ESPN has put him somewhere else."""
        sport = sport_of(state)
        ir, bench = sport.ir_slot_id, sport.bench_slot_id
        tonight = {p.player_id: p.lineup_slot_id for p in today.players}

        def as_todays(m: Move) -> Move:
            to_ir, here = m.to_slot_id == ir, tonight.get(m.player_id, m.from_slot_id)
            # Moved to or from IR already this evening, he is there from tomorrow, and today's board doesn't say so
            return Move(m.player_id, m.from_slot_id if (here == ir) == to_ir else here, ir if to_ir else bench)

        first = [as_todays(m) for m in of_ir]
        sent = await move_door.send(SlotMoves(first, later=first, later_day=state.scoring_period_id), by, today)
        if not sent.shown:
            if all(m in of_ir and m.to_slot_id in (ir, bench) for m in moves):
                return sent if sent.board is not today else sent._replace(board=state)      # it couldn't be read after the send
            raise RosterWritePartial(message="ESPN has the move to or from IR and hasn't shown it yet, so the rest of the "
                                             "lineup waits. Send it again in a minute")
        here = {p.player_id: p.lineup_slot_id for p in sent.board.players}
        rest = [Move(m.player_id, here.get(m.player_id, m.from_slot_id), m.to_slot_id) for m in moves
                if here.get(m.player_id) != m.to_slot_id]
        if not rest:
            return sent
        try:
            sent = await move_door.send(SlotMoves(rest), by, sent.board)
            # The IR moves too: somebody else may have moved one of them again in between
            return sent._replace(shown=sent.shown and SlotMoves(moves).is_on(sent.board))
        except RosterWriteUnknown as exc:
            exc.message = f"The move to or from IR is made. Of the rest we can't say: {exc.message}"
            raise
        except AppError as exc:
            message = f"The move to or from IR is made, and the rest of the lineup isn't: {exc.message}"
            if isinstance(exc, RosterWriteUnavailable):
                raise RosterWritePartial(message=message) from exc
            exc.message = message
            raise

    @staticmethod
    async def _as_the_chip(team, state: LineupState, moves: list[Move], proposal_id: Optional[int]) -> None:
        """Raises unless the moves are those of the AI desk's chip they are sent for (None: of no chip): every move it still
        needs on this board, each player to the slot it names from wherever the board has him, and nothing else. It has to
        be proposed still. Asked before ESPN is."""
        if proposal_id is None:
            return
        from services.dime import proposals  # the proposals module checks moves with this one
        await proposals.for_send(proposal_id, team.user_id, team.team_id, kind=proposals.LINEUP,
                                 scoring_period_id=state.scoring_period_id,
                                 moves=[(m.player_id, m.to_slot_id) for m in moves], board=state)

    @staticmethod
    async def _today_again(team, league_info: LeagueInfo, adapter, state: LineupState) -> LineupState:
        """Today's board after a send that was looked for on tomorrow's. `state`, the one from before it, when it can't be
        read."""
        try:
            return await adapter.read_lineup(team.team_id, league_info, fallback_slot_counts=_roster_slots(team))
        except Exception as exc:
            log.warning("lineup_today_reread_failed", team_id=team.team_id, error=str(exc))
            return state

    @staticmethod
    async def _board_to_write(adapter, team_id: int, league_info: LeagueInfo, expected: int,
                              slots: dict[str, int]) -> LineupState:
        """The board a write checks its moves against and writes over, read without
        our values: the checks need only the slots, the version and the locks, and the
        values are paid for only when a board is handed back (`add_lineup_values`).

        One provider read, of the day the client is editing. ESPN's answer for a requested
        day carries its today (status.latestScoringPeriod), so a later day no longer needs
        today's board read first, and today asked for by number is today's board (a public
        league's plain read and its read of today by number were byte-identical in a
        2026-10-13 preseason probe). Where that read cannot settle it alone, today's board
        decides exactly as it did before:
        - a day that has passed (400 from the read: the day rolled over under the client)
          gets ROSTER_STALE with today's board, never a past day's;
        - a day beyond the season's reach keeps the read's 400;
        - a day ESPN did not place against its own today (no latestScoringPeriod, so our
          calendar did) is placed by the plain read's day: today's edit is written over
          today's plain board, so a calendar that lags ESPN never sends it as FUTURE_ROSTER.

        This trusts status.latestScoringPeriod as today where the old path trusted the plain
        read's top-level scoringPeriodId (the day the client's today board carries). The two
        have only been seen equal, and only in preseason. Were the plain day behind ESPN's
        today, the read above is refused as a passed day and the plain board decides, as
        before. Were it ahead (around the 2 AM ET rollover, say), an edit the client loaded
        as today would go out as FUTURE_ROSTER where the old path sent ROSTER; the later-day
        read and FUTURE_ROSTER already rest on latestScoringPeriod the same way. Opening
        night checks it (docs PENDING_PROD_CHECKS.md item 6); the write's log line carries
        both days, so a write shows which one it went out as.
        """
        direct: Optional[LineupState] = None
        out_of_range: Optional[BadRequestError] = None
        try:
            direct = await adapter.read_lineup(team_id, league_info, fallback_slot_counts=slots,
                                               scoring_period_id=expected, with_values=False)
        except BadRequestError as exc:
            if exc.error_code != "SCORING_PERIOD_OUT_OF_RANGE":
                raise
            out_of_range = exc
        if direct is not None and direct.scoring_period_source == "provider":
            return direct

        today = await adapter.read_lineup(team_id, league_info, fallback_slot_counts=slots, with_values=False)
        if today.scoring_period_id and expected > today.scoring_period_id:
            # A later day after all, and the read of it is the one already made. An earlier
            # day (or today) falls through to the caller's checks with today's board.
            if out_of_range is not None:
                raise out_of_range
            return direct
        return today

    # ---- pipeline route ----

    @staticmethod
    async def evaluate(req: LineupEvaluateReq) -> LineupEvaluationResp:
        league_info, roster_slots = await run_db("lineup.job_team", _load_team_for_job, req.team_id, req.user_id)

        def done(outcome: str, *, reason: Optional[str] = None, state: Optional[LineupState] = None,
                 plan: Optional[Plan] = None, verified: Optional[bool] = None,
                 audit_id: Optional[int] = None) -> LineupEvaluationResp:
            moves = move_results(list(plan.moves), state) if plan and state else []
            data = LineupEvaluationData(
                outcome=outcome, reason=reason, moves=moves,
                unfilled=unfilled_results(plan, sport_of(state)) if plan else [], verified=verified,
                scoring_period_id=state.scoring_period_id if state else None,
                nba_date=state.nba_date if state else None,
                first_game_time_et=state.first_game_time_et if state else None,
                team_name=state.team_name if state else league_info.team_name, audit_id=audit_id,
            )
            log.info("lineup_evaluate", team_id=req.team_id, apply=req.apply, outcome=outcome, reason=reason,
                     move_count=len(moves))
            return LineupEvaluationResp(status=ApiStatus.SUCCESS, message=f"Lineup {outcome}", data=data)

        if sport_of(league_info) is not NBA:        # the night's job is timed by the NBA's tip-offs
            return done("skipped", reason="sport_not_supported")
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).lineup_read:
            return done("skipped", reason="provider_not_supported")

        state = await adapter.read_lineup(req.team_id, league_info, fallback_slot_counts=roster_slots)
        # Dime's holds steer the fill: a pinned player stays put, one it expects to miss counts as out
        plan = await steering.team_fill(req.team_id, state, league_info, caller="auto_lineup")
        if plan.is_noop:
            if req.apply and state.can_write and state.nba_date:
                # Recorded so the daily dedup sees today as handled
                await run_db("lineup.audit_noop", _audit_noop, req.user_id, req.team_id,
                             date.fromisoformat(state.nba_date), state.scoring_period_id)
            return done("noop", state=state, plan=plan)

        apply = req.apply
        if apply and not settings.roster_writes_enabled:
            apply = False  # alerts keep flowing while writes are switched off
        if not apply:
            return done("planned", state=state, plan=plan)

        if not state.can_write:
            return done("skipped", reason=f"can_write:{state.write_blocked_reason}", state=state, plan=plan)
        if state.nba_date != req.nba_date.isoformat():
            return done("skipped", reason="date_mismatch", state=state, plan=plan)
        if await run_db("lineup.auto_counted", _auto_counted_today, req.team_id, req.nba_date):
            return done("skipped", reason="already_applied_today", state=state, plan=plan)

        try:
            fresh, verified, audit_id = await move_door.send(
                SlotMoves(plan.moves), By(req.user_id, req.team_id, league_info, roster_slots, "auto"), state)
        except RosterWriteRejected as exc:
            return done("rejected", reason=exc.message, state=state, plan=plan)
        except ProviderAuthError as exc:
            return done("rejected", reason=f"PROVIDER_AUTH_EXPIRED: {exc.message}", state=state, plan=plan)
        except RosterWriteUnavailable as exc:
            return done("failed", reason=exc.message, state=state, plan=plan)
        return done("applied", state=fresh, plan=plan, verified=verified, audit_id=audit_id)



def _audit_noop(user_id: int, team_id: int, nba_date: date, period: Optional[int]) -> None:
    from db.models.roster_moves import RosterMove
    if _auto_counted_today(team_id, nba_date):
        return
    RosterMove.create(user=user_id, team=team_id, nba_date=nba_date, scoring_period_id=period,
                      source="auto", status="noop", moves=[])


def _describe(moves: list[Move], before: LineupState) -> list[LineupMoveResult]:
    """The applied moves with roles inferred from the board (manual moves carry none)."""
    results, bench = move_results(moves, before), sport_of(before).bench_slot_id
    for r in results:
        if r.from_slot_id == bench and r.to_slot_id != bench:
            r.role = "start"
        elif r.to_slot_id == bench:
            r.role = "bench"
    return results


def _roster_slots(team) -> dict[str, int]:
    league = getattr(team, "league", None)
    return dict(getattr(league, "roster_slots", None) or {})
