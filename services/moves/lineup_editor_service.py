"""
Lineup edits: read the board, validate or plan moves, send them to ESPN through
the private fantasy-writer, verify by re-reading, and audit in usr.roster_moves.

Three entry points share one write chain:

    read_state    GET  /teams/{id}/lineup         the editor's board
    plan_today    GET  /teams/{id}/lineup/plan    fill-only suggestion (never writes), with Dime's holds
    apply_manual  POST /teams/{id}/lineup/moves   the user's own moves, for today or a later day
                                                  (an AI desk lineup chip sends through it too,
                                                  with `proposal_id`)
    evaluate      POST /jobs/lineup/evaluate      the alerts pipeline: plan, and
                                                  apply it for auto-lineup users

Every fill reads the team's holds (services/moves/steering.py): a player Dime pinned stays
where he is, and one it expects to miss counts as out. The user's own moves never do.

Business failures raise the `Roster*` errors below (rendered by the global
handlers with real statuses — see core/responses.ERROR_CODE_STATUS); `evaluate`
catches them and reports an outcome instead, because the pipeline needs a
row per team, not an exception.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Awaitable, Mapping, Optional

from cv_core.errors import (
    AppError,
    AuthorizationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    ProviderAuthError,
    ServiceUnavailableError,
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
    LineupEvaluateReq,
    LineupEvaluationData,
    LineupEvaluationResp,
    LineupMoveReq,
    LineupMoveResult,
    LineupPlanData,
    LineupPlanResp,
    LineupState,
    LineupStateResp,
    LineupUnfilled,
    MoveErrorResp,
)
from services.clients import fantasy_writer_client
from services.measures import signup_steps
from services.moves import steering
from services.clients.fantasy_writer_client import (
    FantasyWriterAuthRejected,
    FantasyWriterRejected,
    FantasyWriterUnavailable,
)
from services.leagues.lineup_planner import Move, Plan, PlannerPlayer, validate_moves
from services.leagues.lineup_read_service import LineupReadService  # noqa: F401  (tests stand in for its read here)
from services.measures.move_metrics import MOVE_SHOWN, UNREAD, recorded
from services.leagues.providers import get_provider_adapter, get_roster_writer, provider_name, unavailable_message  # noqa: TID251 a lineup move, after every check
from services.leagues.write_readback import MAY_BE_MADE, after_no_answer, read_until_shown
from utils.constants import PROVIDER_AUTH_MESSAGES

if TYPE_CHECKING:
    from services.leagues.league_reader import LeagueNow

log = get_logger("lineup_editor")

# What an audit row's error says of a write that ESPN may have taken: it was being sent (the process died there), or it got
# no answer and the roster couldn't be read
IN_FLIGHT = "in_flight"
UNANSWERED = (IN_FLIGHT, MAY_BE_MADE)


# ------------------------------- errors ------------------------------- #


class RosterWriteDisabled(AuthorizationError):
    error_code = "ROSTER_WRITE_DISABLED"
    default_message = "Lineup changes from Court Vision are switched off right now"


class RosterWriteBlocked(ConflictError):
    error_code = "ROSTER_WRITE_BLOCKED"
    default_message = "This lineup cannot be changed from Court Vision"


class RosterStale(ConflictError):
    error_code = "ROSTER_STALE"
    default_message = "Your lineup changed since this page loaded — review the refreshed roster"


class RosterWriteRejected(ConflictError):
    error_code = "ROSTER_WRITE_REJECTED"
    default_message = "ESPN rejected the lineup change"


class RosterMoveInvalid(AppError):
    status_code = 422
    api_status = ApiStatus.VALIDATION_ERROR
    error_code = "ROSTER_MOVE_INVALID"
    default_message = "Those moves are not allowed"
    log_level = "info"


class RosterWriteUnavailable(ServiceUnavailableError):
    error_code = "ROSTER_WRITE_UNAVAILABLE"
    default_message = fantasy_writer_client.UNAVAILABLE_MESSAGE


class RosterWriteUnknown(RosterWriteUnavailable):
    """The write went out and got no answer, and the board can't be read to see whether ESPN made it."""
    error_code = "ROSTER_WRITE_UNKNOWN"
    default_message = ("ESPN didn't answer, so we don't know yet whether the change went through. "
                       "Look at your roster in a minute before you send it again")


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


def _moves_json(moves: list[Move]) -> list[dict[str, Any]]:
    return [{"player_id": m.player_id, "from_slot_id": m.from_slot_id, "to_slot_id": m.to_slot_id,
             "role": m.role, "note": m.note} for m in moves]


def attempt_key(*says: object) -> str:
    """A write's key at the writer, which answers a key it has seen from memory for ten minutes, without asking ESPN. So
    each attempt has its own: a move made again after ESPN refused it, or after it was undone, is a new one."""
    return ":".join([*map(str, says), secrets.token_hex(6)])


def idempotency_key(team_id: int, state: LineupState, moves: list[Move]) -> str:
    digest = hashlib.sha1(json.dumps(_moves_json(moves), sort_keys=True).encode()).hexdigest()[:12]
    return attempt_key(team_id, state.scoring_period_id, state.roster_version, digest)


# ------------------------------- DB (run in the executor) ------------------------------- #


def _audit_insert(user_id: int, team_id: int, nba_date: date, period: Optional[int], source: str,
                  moves: list[dict], key: Optional[str], kind: str = "lineup",
                  trigger_player_id: Optional[int] = None) -> int:
    """Seed the audit row as an in-flight failure; the write chain settles it. `kind` is
    'lineup' (slot moves) or 'transaction' (add/drop, see roster_transaction_service);
    `trigger_player_id` is the NBA id whose verdict an 'availability' row answers."""
    from db.models.roster_moves import RosterMove
    row = RosterMove.create(user=user_id, team=team_id, nba_date=nba_date, scoring_period_id=period,
                            source=source, kind=kind, status="failed", moves=moves, error=IN_FLIGHT,
                            idempotency_key=key, trigger_player_id=trigger_player_id)
    return int(row.id)


def _audit_update(audit_id: int, status: str, *, provider_status: Optional[int] = None,
                  error: Optional[str] = None) -> None:
    from db.models.roster_moves import RosterMove
    (RosterMove.update(status=status, provider_status=provider_status, error=error)
     .where(RosterMove.id == audit_id).execute())
    if status in signup_steps.SENT:
        signup_steps.move_sent(audit_id)


def _audit_taken(audit_id: int, provider_status: Optional[int]) -> None:
    """ESPN took it. Noted before the roster is read back, which can take seconds: if this process dies
    meanwhile, the row doesn't say that nothing went. `_audit_update` settles it after the read."""
    from db.models.roster_moves import RosterMove
    (RosterMove.update(status="applied_unverified", provider_status=provider_status, error="not_read_back")
     .where(RosterMove.id == audit_id).execute())


def unanswered(status: str, error: Optional[str]) -> bool:
    """Whether a row says that its write failed, but ESPN may have taken it all the same."""
    return status == "failed" and error in UNANSWERED


def _moved(moves: list[dict]) -> set[tuple]:
    return {(m["player_id"], m.get("action") or m.get("to_slot_id")) for m in moves}


def unanswered_rows(team_id: int, day: date, source: str) -> list[Any]:
    """The writes of a source on a day that nobody has an answer for, newest first, less those made again since."""
    from db.models.roster_moves import COUNTED_AUTO_STATUSES, RosterMove
    rows = list(RosterMove.select().where((RosterMove.team == team_id) & (RosterMove.nba_date == day)
                                          & (RosterMove.source == source)).order_by(RosterMove.id.desc()))
    if source == "auto" and any(row.status in COUNTED_AUTO_STATUSES for row in rows):
        return []       # the day has its one lineup
    since = {move for row in rows if row.status in signup_steps.SENT for move in _moved(row.moves)}
    return [row for row in rows if unanswered(row.status, row.error) and not _moved(row.moves) <= since]


def _shows(board: LineupState, moves: list[dict]) -> bool:
    """Whether a roster has the moves of an audit row, of either kind."""
    slots = {p.player_id: p.lineup_slot_id for p in board.players}
    return all(m["player_id"] in slots if m.get("action") == "add" else m["player_id"] not in slots if m.get("action") == "drop"
               else slots.get(m["player_id"]) == m["to_slot_id"] for m in moves)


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
                           source: str = "manual", board: Optional[LineupState] = None) -> ApplyLineupMovesResp:
        """The Week desk's lineup write. `source` is the audit row's: 'manual', or 'autopilot' when
        Dime sends its own lineup chip (services/dime/acting.py), through every check made here.
        `board`: the day's, when the caller has just read it (`_board_to_write`)."""
        if not settings.roster_writes_enabled:
            raise RosterWriteDisabled()
        adapter = get_provider_adapter(league_info.provider)
        if not adapter.capabilities(league_info).lineup_write:
            if (sport := sport_of(league_info)) is not NBA:
                raise RosterWriteBlocked(message=f"Lineup changes aren't there for {sport.name.lower()} yet.",
                                         data={"reason": "sport_not_supported"})
            raise RosterWriteBlocked(message=unavailable_message("lineup_changes", league_info.provider),
                                     data={"reason": "provider_not_supported"})

        slots = _roster_slots(team)
        state = board or await LineupEditorService._board_to_write(adapter, team.team_id, league_info,
                                                                   req.expected_scoring_period_id, slots)
        if not state.can_write:
            raise RosterWriteBlocked(data={"reason": state.write_blocked_reason})
        if state.roster_version != req.roster_version or state.scoring_period_id != req.expected_scoring_period_id:
            fresh = await adapter.add_lineup_values(team.team_id, league_info, state)
            raise RosterStale(data={"lineup": fresh.model_dump(mode="json")})

        moves = [Move(m.player_id, m.from_slot_id, m.to_slot_id) for m in req.moves]
        errors = validate_moves(planner_players(state), slot_counts_of(state), moves)
        if errors:
            raise RosterMoveInvalid(data={"errors": [
                MoveErrorResp(player_id=e.player_id, code=e.code, message=e.message).model_dump() for e in errors]})

        if req.proposal_id is not None:
            # An AI desk chip: every move it still needs on this board (each player to the slot it names,
            # from wherever the board has him) and nothing else, still proposed, before ESPN is asked
            from services.dime import proposals  # the proposals module checks moves with this one
            await proposals.for_send(req.proposal_id, team.user_id, team.team_id, kind=proposals.LINEUP,
                                     scoring_period_id=req.expected_scoring_period_id,
                                     moves=[(m.player_id, m.to_slot_id) for m in moves], board=state)

        fresh, verified, audit_id = await LineupEditorService._write(
            user_id=team.user_id, team_id=team.team_id, league_info=league_info, state=state,
            moves=moves, source=source, fallback_slot_counts=slots,
        )
        if fresh is state:
            # The verify read failed, so the board handed back is the one read before the
            # write, without values; it goes out as a full read would have returned it.
            fresh = await adapter.add_lineup_values(team.team_id, league_info, state)
        if req.proposal_id is not None:
            from services.dime import proposals
            await proposals.mark_sent(req.proposal_id, audit_id=audit_id)
            # Dime benched them on purpose: auto-lineup's fill leaves the ones who play that day benched
            await steering.pin_benched(req.proposal_id, state, by="dime" if source == "autopilot" else "user")
        applied = _describe(moves, state)
        return ApplyLineupMovesResp(
            status=ApiStatus.SUCCESS,
            message=f"{len(moves)} move(s) sent to {provider_name(league_info.provider)}"
                    + ("" if verified else " — not yet confirmed"),
            data=ApplyLineupMovesData(lineup=fresh, applied_moves=applied, verified=verified, audit_id=audit_id),
        )

    @staticmethod
    async def apply_lineup(team, league_info: LeagueInfo, scoring_period_id: int,
                           lineup: Mapping[int, int]) -> ApplyLineupMovesResp:
        """A day's whole lineup (each player's slot), sent as the moves that make it from the board
        ESPN has for the day now, through `apply_manual` and its checks. For days sent one after
        another: a day's board changes when ESPN carries an earlier day's edit into it, so its moves
        are known only once that edit is made. A roster that isn't the lineup's is 409 ROSTER_STALE;
        a board that has it already has nothing sent (no data)."""
        adapter = get_provider_adapter(league_info.provider)
        state = await LineupEditorService._board_to_write(adapter, team.team_id, league_info, scoring_period_id,
                                                          _roster_slots(team))
        if state.scoring_period_id != scoring_period_id or {p.player_id for p in state.players} != set(lineup):
            raise RosterStale()
        moves = [LineupMoveReq(player_id=p.player_id, from_slot_id=p.lineup_slot_id, to_slot_id=lineup[p.player_id])
                 for p in state.players if p.lineup_slot_id != lineup[p.player_id]]
        if not moves:
            return ApplyLineupMovesResp(status=ApiStatus.SUCCESS, message="ESPN has this lineup already", data=None)
        return await LineupEditorService.apply_manual(team, league_info, ApplyLineupMovesReq(
            moves=moves, expected_scoring_period_id=scoring_period_id, roster_version=state.roster_version), board=state)

    @staticmethod
    async def _board_to_write(adapter, team_id: int, league_info: LeagueInfo, expected: int,
                              slots: dict[str, int]) -> LineupState:
        """The board `apply_manual` checks the moves against and writes over, read without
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
            fresh, verified, audit_id = await LineupEditorService._write(
                user_id=req.user_id, team_id=req.team_id, league_info=league_info, state=state,
                moves=list(plan.moves), source="auto", fallback_slot_counts=roster_slots,
            )
        except RosterWriteRejected as exc:
            return done("rejected", reason=exc.message, state=state, plan=plan)
        except ProviderAuthError as exc:
            return done("rejected", reason=f"PROVIDER_AUTH_EXPIRED: {exc.message}", state=state, plan=plan)
        except RosterWriteUnavailable as exc:
            return done("failed", reason=exc.message, state=state, plan=plan)
        return done("applied", state=fresh, plan=plan, verified=verified, audit_id=audit_id)

    @staticmethod
    async def settle_unanswered(team_id: int, user_id: int, day: date, source: str) -> None:
        """Ask ESPN's roster about the day's writes that nobody has an answer for (`unanswered`), and set those it shows
        to applied. Nothing is read when there are none; raises what a read of the roster raises."""
        rows = await run_db("lineup.unanswered", unanswered_rows, team_id, day, source)
        if not rows:
            return
        league_info, roster_slots = await run_db("lineup.job_team", _load_team_for_job, team_id, user_id)
        board = await get_provider_adapter(league_info.provider).read_lineup(
            team_id, league_info, fallback_slot_counts=roster_slots)
        if board.nba_date != day.isoformat():
            return
        found: set[tuple] = set()
        for row in rows:
            if (source == "auto" and found) or _moved(row.moves) <= found or not _shows(board, row.moves):
                continue        # one lineup a day counts, and a move that was tried twice was made once
            await run_db("lineup.audit_update", _audit_update, row.id, "applied", provider_status=row.provider_status)
            found |= _moved(row.moves)
        log.info("lineup_unanswered_settled", team_id=team_id, source=source, asked=len(rows), moves_found=len(found))

    # ---- the write chain ----

    @staticmethod
    async def _write(*, user_id: int, team_id: int, league_info: LeagueInfo, state: LineupState,
                     moves: list[Move], source: str, fallback_slot_counts,
                     trigger_player_id: Optional[int] = None) -> tuple[LineupState, bool, int]:
        if not state.nba_date or not state.scoring_period_id:
            raise RosterWriteBlocked(data={"reason": "no_scoring_period"})
        key = idempotency_key(team_id, state, moves)
        trigger = {"trigger_player_id": trigger_player_id} if trigger_player_id is not None else {}
        audit_id = await run_db("lineup.audit_insert", _audit_insert, user_id, team_id,
                                date.fromisoformat(state.nba_date), state.scoring_period_id, source,
                                _moves_json(moves), key, **trigger)
        writer = get_roster_writer(league_info.provider)

        def read(day: Optional[int] = state.scoring_period_id if state.future else None) -> Awaitable[LineupState]:
            return get_provider_adapter(league_info.provider).read_lineup(
                team_id, league_info, fallback_slot_counts=fallback_slot_counts, scoring_period_id=day)

        def shows(board: LineupState) -> bool:
            after = {p.player_id: p.lineup_slot_id for p in board.players}
            return all(after.get(m.player_id) == m.to_slot_id for m in moves)

        try:
            with recorded(source=source, team_id=team_id, kind="lineup"):
                result = await writer.apply_lineup(league_info, state, moves, key)
        except FantasyWriterRejected as exc:
            await run_db("lineup.audit_update", _audit_update, audit_id, "rejected",
                         provider_status=exc.espn_status, error=exc.message)
            raise RosterWriteRejected(message=exc.message, data={"espn_status": exc.espn_status,
                                                                  "espn_error_code": exc.espn_error_code}) from exc
        except FantasyWriterAuthRejected as exc:
            await run_db("lineup.audit_update", _audit_update, audit_id, "failed",
                         provider_status=exc.espn_status, error="provider_auth_rejected")
            raise ProviderAuthError("espn", PROVIDER_AUTH_MESSAGES["espn"]) from exc
        except FantasyWriterUnavailable as exc:
            try:
                # Today too is asked for by its number: once ESPN's day has turned that read is refused, while the plain
                # one would be the next day's lineup, which says nothing about this write
                found = await after_no_answer(exc, lambda: read(state.scoring_period_id), shows)
            except asyncio.CancelledError:
                await run_db("lineup.audit_update", _audit_update, audit_id, "failed",
                             provider_status=exc.espn_status, error=MAY_BE_MADE)
                raise
            await run_db("lineup.audit_update", _audit_update, audit_id, "failed" if found.board is None else "applied",
                         provider_status=exc.espn_status, error=found.says)
            if found.board is None:
                raise (RosterWriteUnavailable() if found.known else RosterWriteUnknown()) from exc
            return found.board, True, audit_id

        try:
            await run_db("lineup.audit_taken", _audit_taken, audit_id, result.espn_status)
            # ESPN's reads can trail the write: read again a little later while it doesn't show yet.
            fresh, verified, reads = await read_until_shown(read, shows)
        except asyncio.CancelledError:
            # Cancelled while waiting for the write to show (Dime's turn timing out, a shutdown).
            # ESPN took it: settle the row the same way before the cancellation goes on.
            await run_db("lineup.audit_update", _audit_update, audit_id, "applied_unverified",
                         provider_status=result.espn_status, error="verify_read_cancelled")
            raise
        except Exception as exc:
            # ESPN took the write and only the read-back failed: the row stays applied, just unverified,
            # and says why.
            await run_db("lineup.audit_update", _audit_update, audit_id, "applied_unverified",
                         provider_status=result.espn_status, error=f"verify_read_failed: {exc}")
            MOVE_SHOWN.refused(UNREAD, source=source, team=team_id, kind="lineup")
            log.warning("lineup_write_unverified", team_id=team_id, source=source, move_count=len(moves),
                        scoring_period_id=state.scoring_period_id,
                        current_scoring_period_id=state.current_scoring_period_id,
                        espn_status=result.espn_status, error=str(exc))
            return state, False, audit_id

        await run_db("lineup.audit_update", _audit_update, audit_id,
                     "applied" if verified else "applied_unverified", provider_status=result.espn_status)
        MOVE_SHOWN(verified, source=source, team=team_id, kind="lineup", why=f"not after {reads} reads")
        # Both days, so a write shows whether it went out as today's (ROSTER: the two are equal)
        # or a later day's (FUTURE_ROSTER); see _board_to_write on ESPN's two todays.
        log.info("lineup_write_applied", team_id=team_id, source=source, move_count=len(moves), verified=verified,
                 reads=reads, scoring_period_id=state.scoring_period_id,
                 current_scoring_period_id=state.current_scoring_period_id,
                 espn_status=result.espn_status, idempotent_replay=result.idempotent_replay)
        return fresh, verified, audit_id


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
