"""
Dime acting on its own (the Dime autopilot plan, step 5, "Its own moves").

A check-in decides with `log_decision`. When a decision is a change and cites the
proposal that checked it, that decision is the commitment, and the team's automation
levels (services/moves/autonomy.py) say what happens next:

    review   the move's rows aren't all at AI (or check-ins are paused, or acting is
             off on the server): the proposal stays what Dime would have done (step 3)
    ai       every row the move counts under is at AI: the proposal becomes a chip,
             is held to the policy, and is sent by the server

One move needs no level: the one the user named on an ask and let Dime send (`_approval`;
services/dime/ask_moves.py). When that ask runs, that very move is sent whatever the rows and check-ins
say. It is the user's move, so it counts toward none of Dime's own limits (the add cap, auto-pause) and is
filed under `ask`. The server's switches, a pause made after the approval, the league's limits and a protected
player still stop it.

Sending goes through exactly the routes the user's own sends take, with the chip's
`proposal_id`, so every check those routes make still runs and the chip is marked
sent: a roster transaction (`RosterTransactionService.apply`), a scheduled pickup
(`ScheduledPickupService.schedule`), a lineup write (`LineupEditorService.
apply_manual`), the holds route (`apply_holds`), the lane routes and a pickup's
cancel. An ESPN write is audited in usr.roster_moves as source `autopilot`, which
the auto-lineup once-a-day index never counts; a pickup Dime schedules is marked
`made_by_autopilot` so the executor's write for it says so too.

The policy (`blocked_by`), checked just before the send, every rule a line in the
plan's Guardrails table:

    switches       AI_ENABLED, AUTOPILOT_ENABLED, the team's Pause and allowlist,
                   ROSTER_WRITES_ENABLED for an ESPN write
    caps           Dime's own adds: AUTOPILOT_ADDS_PER_DAY on the move's day (lanes keep
                   their own budget)
    league         the league's own add limits, which every add counts toward (the user's,
                   the lanes', Dime's): the matchup's total and the season's, less the
                   pickups already scheduled. They are ESPN's settings, read off the board, so
                   the matchup's cap is the league's; a per-game-day limit is a matchup total
                   too, usable on any day (`services.leagues.acquisitions`; ESPN still applies them at
                   the write). Dime may use all of them (James, 2026-11-15): the playbook says
                   to pace them
    protected      never drops a player the user protected (the roster lock). A team Dime
                   starts acting on gets its first draft picks protected, once
                   (`roster_protection.seed`, from the check-in's start); Dime's own keep
                   holds already refuse at the proposal

A player Dime added may be dropped again the next day: streaming a spot day by day is
the point of a stream move.

Every committed change on rows at AI is a row in usr.autopilot_actions:
sent, blocked (with the rule), refused (the route or ESPN said no) or failed. One
per proposal, so a second decision citing the same move never sends it twice. A
move that is blocked or refused stays a chip the user can still send.

Commits run one at a time per team (`_lock`), so the caps count every send before them.

A check-in whose process died may have been in the middle of a send: ESPN has the add, the log doesn't say so, and
ESPN's own board can trail it. A chip names its write (usr.roster_moves) or its pickup before that goes out, so
`settle_cut_off` reads there what became of it before the check-in is run again. One ESPN may have taken counts as
sent, as rule `unconfirmed`.

Auto-pause (`_after`): the team pauses itself (paused_by `system`, the Pause the
user lifts) and emails the user after AUTOPILOT_PAUSE_REFUSED refused writes in a
day, AUTOPILOT_PAUSE_SAME_BLOCK blocks by the same rule in a day, or any ESPN
credential error. A switch that is off is not Dime's doing and never counts.

Nothing here runs in the AI desk's chat: there the user is present and confirms
every chip. Only a check-in's own `log_decision` commits.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import partial
from typing import Any, Optional

from peewee import JOIN, IntegrityError, fn

from cv_core.alert_channels import DIME_PAUSED
from cv_core.errors import AppError, ProviderAuthError
from cv_core.logging import get_logger
from cv_core.sports import NBA
from core.settings import settings
from db.base import db_operation, run_db
from db.models.ai_conversations import AiProposal
from db.models.autopilot import AiAsk, AiCheckin, AiDecision, Autopilot, AutopilotAction
from cv_core import schedule_service
from services.clients import notifier_client
from services.clients.flows_client import FlowsUnavailable
from services.moves import roster_protection, steering, waiting_pickups
from services.leagues.acquisitions import budget_block, matchup_room, season_room
from services.moves import autonomy
from services.dime import ask_moves, asks, proposals
from services.moves.scheduled_pickup_service import rollover_at
from services.moves.move_door import IN_FLIGHT
from services.leagues.write_readback import MAY_BE_MADE

log = get_logger("ai.acting")

SENT, BLOCKED, REFUSED, FAILED = "sent", "blocked", "refused", "failed"
OUTCOMES = (SENT, BLOCKED, REFUSED, FAILED)
AUTOPILOT = "autopilot"          # usr.roster_moves.source of every ESPN write Dime makes itself

# The policy's rules, as `rule` names them
R_AI_OFF, R_AUTOPILOT_OFF, R_PAUSED, R_NOT_ALLOWED = "ai_off", "autopilot_off", "paused", "not_allowed"
R_WRITES_OFF, R_EXPIRED = "writes_off", "expired"
R_CAP_DAY, R_LEAGUE = "cap_day", "league_limit"
R_CREDENTIALS = "credentials"
# On a sent action: no answer of ESPN's was seen, so ESPN may not have taken it (`_became`)
R_UNCONFIRMED = "unconfirmed"
# What the move log holds of a write that may have been made, and why nobody knows
UNCONFIRMED = {IN_FLIGHT: "the check-in was cut off before ESPN answered", MAY_BE_MADE: "ESPN didn't answer"}
# The user protected the drop (the roster lock, services/moves/roster_protection.py). Dime can't propose
# that drop, so one stopped here was proposed before the protection: not Dime's mistake either.
R_USER_PROTECTED = "user_protected"
# Switches: off, they stop Dime, but trying wasn't Dime's mistake, so they never count toward auto-pause
SWITCHES = frozenset({R_AI_OFF, R_AUTOPILOT_OFF, R_PAUSED, R_NOT_ALLOWED, R_WRITES_OFF, R_EXPIRED, R_USER_PROTECTED})
# The chips whose send is an ESPN write (a lane start writes nothing at once, but its pickups will)
_WRITES = frozenset({proposals.TRANSACTION, proposals.SCHEDULED, proposals.LINEUP})
MESSAGE_MAX = 400
# What the move the user approved on an ask is filed under, in place of an automation: it counts toward nothing
ASK = "ask"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Verdict:
    """What became of a committed change: `review` (logged, never sent) or `ai` (Dime handled it)
    and, when Dime acted, the outcome, the rule or error behind it, and the words the user and the
    model read."""

    level: str
    outcome: Optional[str] = None
    rule: Optional[str] = None
    message: str = ""
    audit_id: Optional[int] = None
    action_id: Optional[int] = None
    paused: Optional[str] = None     # the team paused itself on this one: why

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {"level": self.level, "outcome": self.outcome, "message": self.message}
        if self.rule:
            out["rule"] = self.rule
        if self.paused:
            out["paused"] = self.paused
        return out


# ------------------------------- DB ------------------------------- #


@db_operation("acting.autopilot_row")
def _autopilot_row(team_id: int) -> Optional[Autopilot]:
    return Autopilot.get_or_none(Autopilot.team_id == team_id)


@db_operation("acting.proposal")
def _proposal(proposal_id: int) -> Optional[AiProposal]:
    return AiProposal.get_or_none(AiProposal.id == proposal_id)


@db_operation("acting.promote")
def _promote(proposal_id: int, summary: str, now: datetime) -> bool:
    """A shadow proposal made a live chip: one conditional write, so only a shadow row moves."""
    return (AiProposal.update(state=proposals.PROPOSED, summary=summary, updated_at=now)
            .where((AiProposal.id == proposal_id) & (AiProposal.state == proposals.SHADOW)
                   & (AiProposal.expires_at > now))
            .execute()) > 0


@db_operation("acting.action_of")
def _action_of(proposal_id: int) -> Optional[AutopilotAction]:
    return AutopilotAction.get_or_none(AutopilotAction.proposal_id == proposal_id)


@db_operation("acting.pickup_row")
def _pickup_committed_under(pickup_id: int) -> tuple[Optional[str], Optional[datetime]]:
    """The automation a pickup Dime scheduled counts under, from its chip's action (the chip carries the pickup
    it became), and for one the user approved on their ask (`ASK`) when they did. Nones when no action names it."""
    row = (AutopilotAction.select(AutopilotAction.capability, AiAsk.approved_at)
           .join(AiProposal, on=(AutopilotAction.proposal_id == AiProposal.id))
           .join(AiAsk, JOIN.LEFT_OUTER, on=(AiAsk.checkin_id == AutopilotAction.checkin_id))
           .where((AiProposal.pickup_id == pickup_id) & (AiProposal.kind == proposals.SCHEDULED)
                  & (AutopilotAction.outcome == SENT))
           .order_by(AutopilotAction.id.desc()).tuples().first())
    if row is None:
        return None, None
    capability, approved_at = row
    return capability, approved_at if capability == ASK else None


@db_operation("acting.pickup_being_sent")
def _being_sent(pickup_id: int) -> Optional[tuple[AiProposal, AiCheckin]]:
    """The chip a pickup of Dime's was sent from, and the check-in that sent it. The chip names the pickup before it goes out
    (proposals.name_pickup), and its action is written only afterwards: one that is due at once can be made in between."""
    row = (AiDecision.select(AiDecision, AiProposal, AiCheckin)
           .join(AiProposal, on=(AiDecision.proposal_id == AiProposal.id), attr="chip")
           .switch(AiDecision).join(AiCheckin, on=(AiDecision.checkin_id == AiCheckin.id), attr="run")
           .where((AiProposal.pickup_id == pickup_id) & (AiProposal.kind == proposals.SCHEDULED))
           .order_by(AiDecision.id.desc()).first())
    return (row.chip, row.run) if row is not None else None


async def _committed_under(pickup_id: int) -> tuple[Optional[str], Optional[datetime]]:
    """`_pickup_committed_under`, also while the pickup's action isn't written yet: then as it will be written."""
    under, approved_at = await _pickup_committed_under(pickup_id)
    sending = await _being_sent(pickup_id) if under is None else None
    if sending is None:
        return under, approved_at
    chip, checkin = sending
    approved_at = await _approval(checkin, chip)
    return _under(checkin, chip, approved=approved_at is not None), approved_at


@db_operation("acting.record")
def _record(**fields: Any) -> Optional[AutopilotAction]:
    """The action, or None when another decision recorded this proposal first. Anything else the table refuses is raised."""
    return next(iter(AutopilotAction.insert(**fields).on_conflict_ignore().returning(AutopilotAction).execute()), None)


@db_operation("acting.adds_sent")
def _adds_sent(team_id: int, start: date, end: date) -> int:
    """Dime's own adds that went out for days start..end (the ones the user approved are theirs)."""
    total = (AutopilotAction.select(fn.COALESCE(fn.SUM(AutopilotAction.adds), 0))
             .where((AutopilotAction.team_id == team_id) & (AutopilotAction.outcome == SENT)
                    & (AutopilotAction.capability != ASK)
                    & (AutopilotAction.nba_date.between(start, end)))
             .scalar())
    return int(total or 0)


@db_operation("acting.unrecorded")
def _unrecorded(checkin_id: int) -> list[tuple[int, AiProposal]]:
    """The adds and drops a check-in logged as changes that no action tells of, each with its decision's id.
    Its other moves are safe to make twice, and what they changed is read back at once."""
    rows = (AiDecision.select(AiDecision, AiProposal)
            .join(AiProposal, on=(AiDecision.proposal_id == AiProposal.id), attr="chip")
            .join(AutopilotAction, JOIN.LEFT_OUTER, on=(AutopilotAction.proposal_id == AiProposal.id))
            .where(AiDecision.checkin_id == checkin_id, AiDecision.call == "change",
                   AiProposal.kind.in_([proposals.TRANSACTION, proposals.SCHEDULED]),
                   AiProposal.state != proposals.SHADOW, AutopilotAction.id.is_null())
            .order_by(AiDecision.id))
    return [(row.id, row.chip) for row in rows]


@db_operation("acting.write_of")
def _write_of(audit_id: int) -> Any:
    """The write of an add or drop Dime was sending, by its usr.roster_moves row. None when the user has sent
    the chip since: it names theirs."""
    from db.models.roster_moves import RosterMove
    return RosterMove.get_or_none((RosterMove.id == audit_id) & (RosterMove.source == AUTOPILOT))


@db_operation("acting.pending_days")
def _pending_days(team_id: int) -> list[date]:
    return waiting_pickups.days(team_id)


@db_operation("acting.count_since")
def _count_since(team_id: int, since: datetime, outcome: str, rule: Optional[str] = None) -> int:
    where = ((AutopilotAction.team_id == team_id) & (AutopilotAction.outcome == outcome)
             & (AutopilotAction.capability != ASK) & (AutopilotAction.created_at >= since))
    if rule is not None:
        where &= AutopilotAction.rule == rule
    return AutopilotAction.select().where(where).count()


@db_operation("acting.approval_used")
def _approval_used(checkin_id: int) -> bool:
    return (AutopilotAction.select().where((AutopilotAction.checkin_id == checkin_id)
                                           & (AutopilotAction.capability == ASK)).exists())


async def _approval(checkin: Any, row: Any) -> Optional[datetime]:
    """When the user let Dime send this move: the check-in runs their ask, and the proposal is the very move
    they approved on it, not tried yet. None for any other: an approval is good for one try."""
    if getattr(checkin, "kind", None) != ASK or await _approval_used(checkin.id):
        return None
    ask = (await asks._of_checkins([checkin.id])).get(checkin.id)
    if ask is None or ask.approved_at is None or not ask_moves.is_it(ask.move, row):
        return None
    return _aware(ask.approved_at)


def _paused_since(autopilot: Any, approved_at: datetime) -> bool:
    """Dime was paused on the team after the user approved the move. One that was paused already isn't asked: a
    team needs no check-ins for the user's own move."""
    return autopilot is not None and autopilot.paused_at is not None and _aware(autopilot.paused_at) > approved_at


async def _team(team_id: int, user_id: int) -> tuple[Any, Any]:
    """The team as the routes get it (owned, credentials hydrated), or (None, None)."""
    from services.leagues.owned_teams import ensure_team_owned, load_owned_league_info, sport_played
    team = await run_db("acting.team", ensure_team_owned, team_id, user_id)
    if team is None or sport_played(team) is not NBA:       # it only knows how to run a basketball team
        return None, None
    return team, await load_owned_league_info(team)


@db_operation("acting.pause")
def _pause(team_id: int, reason: str, now: datetime) -> bool:
    """Pause the team on Dime's own account; False when it was already paused."""
    return (Autopilot.update(paused_at=now, paused_by="system", paused_reason=reason[:200], updated_at=now)
            .where((Autopilot.team_id == team_id) & Autopilot.paused_at.is_null(True))
            .execute()) > 0


@db_operation("acting.actions_of_decisions")
def _of_decisions(decision_ids: list[int]) -> dict[int, AutopilotAction]:
    if not decision_ids:
        return {}
    return {a.decision_id_id: a for a in AutopilotAction.select().where(AutopilotAction.decision_id.in_(decision_ids))}


@db_operation("acting.recent")
def _recent(team_id: int, limit: int) -> list[AutopilotAction]:
    return list(AutopilotAction.select().where(AutopilotAction.team_id == team_id)
                .order_by(AutopilotAction.created_at.desc(), AutopilotAction.id.desc()).limit(limit))


# ------------------------------- shapes ------------------------------- #


def action_view(row: Any) -> dict[str, Any]:
    """An action as a decision block carries it (an `AiDecisionAction`)."""
    return {"outcome": row.outcome, "rule": row.rule, "message": row.message,
            "at": _aware(row.created_at).isoformat() if row.created_at else None}


async def actions_of(decision_ids: list[int]) -> dict[int, dict[str, Any]]:
    """The action each decision led to, by decision id (the ones that led to none are absent)."""
    rows = await _of_decisions(decision_ids)
    return {did: action_view(a) for did, a in rows.items()}


def live_summary(row: Any) -> str:
    """The chip's own words once it is live: what its kind says outside a check-in."""
    action = row.action or {}
    if row.kind in (proposals.TRANSACTION, proposals.SCHEDULED):
        return proposals.summary_of(row.kind, row.add_name, row.drop_name, row.nba_date)
    if row.kind == proposals.LINEUP:
        return proposals.lineup_summary(row.moves or [], row.nba_date, row.nba_date == schedule_service.get_nba_today())
    from services.dime import steering as ai_steering   # it builds on proposals, as this does
    if row.kind == proposals.STEER:
        return ai_steering.steer_summary(action.get("holds") or [], action.get("clear") or [], False)
    if row.kind == proposals.LANE:
        holder = (action.get("holder") or {}).get("name") or "the spot's player"
        end = date.fromisoformat(action["end_date"]) if action.get("end_date") and action.get("op") == "start" else None
        return ai_steering.lane_summary(action.get("op") or "start", holder, end_date=end, gain=action.get("gain"),
                                        adds=action.get("adds"), shadow=False)
    if row.kind == proposals.CANCEL_PICKUP:
        drop = action.get("drop") or {}
        return ai_steering.pickup_summary((action.get("add") or {}).get("name") or "a player", drop.get("name"),
                                          row.nba_date, action.get("lane_id") is not None, False)
    return row.summary


# ------------------------------- the policy ------------------------------- #


async def blocked_by(team: Any, league_info: Any, row: Any, autopilot: Any, now: datetime,
                     approved_at: Optional[datetime] = None) -> Optional[tuple[str, str]]:
    """The first rule the move breaks, as (rule, the sentence the user reads); None when it may go.
    `approved_at`: when the user approved this very move on their ask (`_approval`)."""
    from services.dime import checkins
    team_id = team.team_id
    if not settings.ai_enabled:
        return R_AI_OFF, "The AI is switched off"
    if not settings.autopilot_enabled:
        return R_AUTOPILOT_OFF, "Autopilot is switched off on the server"
    if approved_at is not None:
        if _paused_since(autopilot, approved_at):
            return R_PAUSED, "Dime was paused on this team after you approved the move"
    elif autopilot is None or autopilot.paused_at is not None:
        return R_PAUSED, "Autopilot is paused on this team"
    if not checkins.allowed(team_id, team.user_id):
        return R_NOT_ALLOWED, "This team's account no longer has CV AI"
    if _aware(row.expires_at) <= now:
        return R_EXPIRED, "The move's day has started, so it can't be sent as proposed"
    if row.kind in _WRITES or (row.kind == proposals.LANE and (row.action or {}).get("op") == "start"):
        if not settings.roster_writes_enabled:
            return R_WRITES_OFF, "Roster writes are switched off on the server"
    if row.kind not in (proposals.TRANSACTION, proposals.SCHEDULED):
        return None

    pending: list[date] = []
    if row.add_player_id is not None:
        if approved_at is None and await _adds_sent(team_id, row.nba_date, row.nba_date) >= settings.autopilot_adds_per_day:
            return R_CAP_DAY, (f"Dime has made its {settings.autopilot_adds_per_day} add(s) for "
                               f"{row.nba_date:%a %b} {row.nba_date.day}")
        # Before the board: a pickup made between the two reads is then counted twice, never missed
        pending = await _pending_days(team_id)
    board = await proposals._board(team, league_info)
    if row.add_player_id is not None:
        league = budget_block(board.acquisitions, row.nba_date, pending=pending)
        if league is not None:
            return R_LEAGUE, f"The league's add limit: {league}"
    if row.drop_player_id is not None:
        held = next((p for p in board.players if p.player_id == row.drop_player_id), None)
        name = held.name if held else (row.drop_name or "That player")
        if row.drop_player_id in await roster_protection.ids(team_id):
            return R_USER_PROTECTED, f"{name} is protected, so Dime never drops him"
    return None


# A pickup Dime scheduled itself, re-checked when it comes due: its reasons (usr.scheduled_pickups.reason)
P_OFF, P_PAUSED = "dime_off", "dime_paused"
P_NOT_ALLOWED, P_NOT_ACTING = "dime_not_allowed", "dime_not_acting"


async def pickup_block(team_id: int, user_id: int, pickup_id: Optional[int] = None) -> Optional[tuple[str, str]]:
    """Whether Dime still sends adds and drops itself on the team, asked when a pickup it scheduled
    comes due (services/moves/scheduled_pickup_service.py): the switches, the team's pause and the level
    of the automation the pickup was committed under as they are now, not as they were when it was
    scheduled. That automation is daily actions, or late scratches for a pickup an event check-in
    scheduled (`pickup_id` finds which; without one, or with no action on record, daily actions). One the
    user approved on their ask waits for no automation, and only a pause made since stops it.
    (reason, sentence) when the pickup may no longer go; None when it may. The add caps aren't
    asked again: the pickup counted toward them when it was scheduled."""
    from services.dime import checkins
    if not settings.ai_enabled or not settings.autopilot_enabled:
        return P_OFF, "Dime is switched off on the server"
    autopilot = await _autopilot_row(team_id)
    row, approved_at = await _committed_under(pickup_id) if pickup_id is not None else (None, None)
    if approved_at is not None:
        if _paused_since(autopilot, _aware(approved_at)):
            return P_PAUSED, "Dime was paused on this team after you approved the move"
    elif autopilot is None or autopilot.paused_at is not None:
        return P_PAUSED, "Dime is paused on this team"
    if not checkins.allowed(team_id, user_id):
        return P_NOT_ALLOWED, "This team's account no longer has CV AI"
    if approved_at is not None:
        return None
    if row != autonomy.LATE_SCRATCH:
        row = autonomy.DAILY_ACTIONS
    if not autonomy.at_ai(autopilot, row):
        return P_NOT_ACTING, f"{autonomy.LABELS[row]} aren't at AI on this team any more"
    return None


async def approved_as_is(pickup_id: int) -> bool:
    """Whether the user approved this very pickup on their ask: it is then made as they read it or not at all."""
    return (await _committed_under(pickup_id))[0] == ASK


# ------------------------------- the send ------------------------------- #


async def _send(team: Any, league_info: Any, row: Any, checkin: AiCheckin) -> tuple[str, Optional[int]]:
    """Send the chip through its route, as the user's tray or the Week desk would; returns the route's
    message and the usr.roster_moves row of an ESPN write. Raises what the route raises, and TakenOver
    for an add or a drop when a later run than `checkin`'s has begun."""
    from schemas.lineup_editor import ApplyLineupMovesReq, LineupMoveReq
    from schemas.roster_transaction import RosterTransactionReq
    from schemas.scheduled_pickup import SchedulePickupReq
    from schemas.stream_lane import StreamLaneStartReq, StreamLaneUpdateReq
    from services.dime import steering as ai_steering
    from services.moves.lineup_editor_service import LineupEditorService
    from services.moves.roster_transaction_service import RosterTransactionService
    from services.moves.scheduled_pickup_service import ScheduledPickupService
    from services.moves.stream_lane_service import StreamLaneService

    action = row.action or {}
    this_run = (row.id, checkin.id, checkin.runs or 0)
    if row.kind == proposals.TRANSACTION:
        board = await proposals._board(team, league_info)
        req = RosterTransactionReq(add_player_id=row.add_player_id, drop_player_id=row.drop_player_id,
                                   expected_scoring_period_id=board.scoring_period_id,
                                   roster_version=board.roster_version, proposal_id=row.id)
        resp = await RosterTransactionService.apply(team, league_info, req, source=AUTOPILOT,
                                                   before_send=partial(proposals.name_write, *this_run))
        return resp.message, resp.data.audit_id if resp.data else None
    if row.kind == proposals.SCHEDULED:
        req = SchedulePickupReq(add_player_id=row.add_player_id, drop_player_id=row.drop_player_id,
                                scoring_period_id=row.scoring_period_id, proposal_id=row.id,
                                start_over_idle=proposals.starts_over_idle(row))
        resp = await ScheduledPickupService.schedule(team, league_info, req, by_autopilot=True,
                                                     before_send=partial(proposals.name_pickup, *this_run))
        return resp.message, None
    if row.kind == proposals.LINEUP:
        board = await proposals._board(team, league_info)
        if board.scoring_period_id is not None and row.scoring_period_id > board.scoring_period_id:
            board = await proposals._board(team, league_info, scoring_period_id=row.scoring_period_id)
        moves = proposals.live_moves(board, row)
        if not moves:
            await proposals.mark_sent(row.id)
            # Nothing to write, but the chip still says who sits: the fill mustn't start them again
            await steering.pin_benched(row.id, board, by="dime")
            return "The lineup was already set this way on ESPN", None
        req = ApplyLineupMovesReq(
            moves=[LineupMoveReq(player_id=m.player_id, from_slot_id=m.from_slot_id, to_slot_id=m.to_slot_id)
                   for m in moves],
            expected_scoring_period_id=board.scoring_period_id, roster_version=board.roster_version,
            proposal_id=row.id)
        resp = await LineupEditorService.apply_manual(team, league_info, req, source=AUTOPILOT)
        return resp.message, resp.data.audit_id if resp.data else None
    if row.kind == proposals.STEER:
        made = await ai_steering.apply_holds(team, row.id, by="dime")
        cleared = len(action.get("clear") or [])
        return f"Set {made} hold(s)" + (f", cleared {cleared}" if cleared else ""), None
    if row.kind == proposals.LANE:
        op = action.get("op")
        if op == "start":
            holder = (action.get("holder") or {}).get("espn_id")
            resp = await StreamLaneService.start(team, league_info,
                                                 StreamLaneStartReq(player_id=holder, proposal_id=row.id), by="dime")
        elif op in ("pause", "resume"):
            resp = await StreamLaneService.update(
                team, league_info, action.get("lane_id"),
                StreamLaneUpdateReq(status="paused" if op == "pause" else "active", proposal_id=row.id), by="dime")
        else:
            resp = await StreamLaneService.stop(team, action.get("lane_id"), row.id, by="dime")
        return resp.message, None
    if row.kind == proposals.CANCEL_PICKUP:
        resp = await ScheduledPickupService.cancel(team, action.get("pickup_id"), row.id)
        return resp.message, None
    raise AppError("AI_PROPOSAL_INVALID", f"Dime can't send a {row.kind} chip itself")


def _classify(exc: BaseException) -> tuple[str, str, str]:
    """(outcome, rule, message) for what a route raised."""
    from services.moves.lineup_editor_service import RosterWriteDisabled
    from services.moves.move_door import RosterWriteRejected
    if isinstance(exc, ProviderAuthError):
        return FAILED, R_CREDENTIALS, "ESPN refused the team's credentials"
    if isinstance(exc, RosterWriteDisabled):
        return BLOCKED, R_WRITES_OFF, "Roster writes are switched off on the server"
    if isinstance(exc, RosterWriteRejected):
        return REFUSED, "espn_rejected", f"ESPN refused it: {exc.message}"
    if isinstance(exc, AppError):
        code = exc.error_code or "error"
        if 400 <= (exc.status_code or 500) < 500:
            return REFUSED, code, exc.message
        return FAILED, code, exc.message
    return FAILED, "error", "Something went wrong sending it"


# ------------------------------- auto-pause ------------------------------- #


async def _after(team: Any, league_info: Any, verdict: Verdict, now: datetime) -> Optional[str]:
    """Pause the team when this outcome is the one that should stop it; the reason when it did."""
    since = rollover_at(schedule_service.get_nba_today())
    reason: Optional[str] = None
    if verdict.outcome == FAILED and verdict.rule == R_CREDENTIALS:
        reason = "ESPN refused the team's credentials"
    elif verdict.outcome == REFUSED:
        n = await _count_since(team.team_id, since, REFUSED)
        if n >= settings.autopilot_pause_refused:
            reason = f"{n} of its moves were refused today"
    elif verdict.outcome == BLOCKED and verdict.rule not in SWITCHES:
        n = await _count_since(team.team_id, since, BLOCKED, verdict.rule)
        if n >= settings.autopilot_pause_same_block:
            reason = f"the policy stopped the same kind of move {n} times today ({verdict.rule})"
    if reason is None:
        return None
    if not await _pause(team.team_id, reason, now):
        return None
    log.warning("autopilot_auto_paused", team_id=team.team_id, reason=reason, rule=verdict.rule)
    try:
        await _email_paused(team, league_info, reason, verdict, now)
    except Exception:
        log.exception("autopilot_pause_email_failed", team_id=team.team_id)
    return reason


def pause_email(team_name: str, reason: str, last: str) -> tuple[str, str]:
    subject = f"Dime paused itself on {team_name}"
    body = "\n".join([
        f"Dime stopped acting on {team_name}: {reason}.",
        "",
        f"The last move it tried: {last}",
        "",
        "Nothing more goes out on its own until you resume it, and its check-ins wait too. Your own moves,",
        "auto-lineup and your stream lanes are untouched. Resume it in Account, AI and automation:",
        f"{settings.frontend_url.rstrip('/')}/account?v=automation",
        "",
        "-- Court Vision",
    ])
    return subject, body


async def _email_paused(team: Any, league_info: Any, reason: str, verdict: Verdict, now: datetime) -> None:
    """Tell the owner Dime paused, by email or push as they picked for it (a tap on the push opens
    Account, AI and automation, where Dime is resumed)."""
    subject, body = pause_email(getattr(league_info, "team_name", None) or "your team", reason, verdict.message)
    await notifier_client.alert(team.user_id, f"dime-paused/{team.team_id}/{now.isoformat()}", {
        "kind": DIME_PAUSED, "team_id": team.team_id, "title": subject, "line": "", "body": body,
        "url": "/account?v=automation", "tag": ""})


# ------------------------------- the commitment ------------------------------- #


# A check-in's tool calls run together (agent._run_tools), and two decisions in one response
# could each pass the caps before either is recorded: one commit at a time per team. One
# check-in runs per team (the database says so), in this process.
_locks: dict[int, asyncio.Lock] = {}


def _lock(team_id: int) -> asyncio.Lock:
    return _locks.setdefault(team_id, asyncio.Lock())


def _under(checkin: AiCheckin, row: AiProposal, *, approved: bool) -> str:
    """What a move counts under: the automation it is for, or `ASK` for the one the user approved."""
    return ASK if approved else autonomy.primary(
        autonomy.rows_of(row, event=autonomy.is_event(getattr(checkin, "kind", None))))


def _entry(checkin: AiCheckin, user_id: int, decision_id: int, row: AiProposal, now: datetime, *,
           approved: bool) -> dict[str, Any]:
    """An action's row, without what became of the move. `approved`: it is the move the user approved."""
    return dict(team_id=checkin.team_id_id, user_id=user_id, checkin_id=checkin.id, decision_id=decision_id,
                proposal_id=row.id, capability=_under(checkin, row, approved=approved), kind=row.kind,
                nba_date=row.nba_date, adds=autonomy.adds_of(row), created_at=now)


def _moved(row: AiProposal) -> str:
    """The move as its route says it was made."""
    parts = [f"Added {row.add_name}"] if row.add_player_id is not None else []
    return ", ".join(parts + ([f"Dropped {row.drop_name}"] if row.drop_player_id is not None else []))


async def _became(row: AiProposal) -> Optional[Verdict]:
    """What a send that was cut off, or that ESPN never answered, came to, from the write or the pickup the chip
    names; None when none went out, so the move can be made again."""
    if row.kind == proposals.SCHEDULED:
        from services.moves.scheduled_pickup_service import ScheduledPickupService
        if row.pickup_id is None or not await ScheduledPickupService.got_in(row):
            return None
        await proposals.mark_sent(row.id, pickup_id=row.pickup_id)
        return Verdict(autonomy.AI, SENT, None, f"Sent by Dime: Pickup of {row.add_name} scheduled")
    write = await _write_of(row.audit_id) if row.audit_id is not None else None
    if write is None:
        return None
    if write.status in ("applied", "applied_unverified"):
        await proposals.mark_sent(row.id, audit_id=write.id)
        unsure = "" if write.status == "applied" else ", not yet confirmed"
        return Verdict(autonomy.AI, SENT, None, f"Sent by Dime: {_moved(row)}{unsure}", write.id)
    if (but := UNCONFIRMED.get(write.error or "")) is not None:
        # The chip stays as it is: if ESPN didn't take the move, the user can still send it
        return Verdict(autonomy.AI, SENT, R_UNCONFIRMED, f"Sent by Dime: {_moved(row)}, but {but}. If your roster "
                       "doesn't show it, the chip is still yours to send", write.id)
    if write.status == "rejected":
        return Verdict(autonomy.AI, REFUSED, "espn_rejected",
                       f"ESPN refused it: {write.error}; left as a chip for the user", write.id)
    return Verdict(autonomy.AI, FAILED, "error", "Something went wrong sending it; left as a chip for the user", write.id)


async def settle_cut_off(checkin: AiCheckin, only: Optional[int] = None) -> None:
    """Record the adds and drops a check-in's cut-off run was sending, so that the caps count them and
    its next run doesn't make them again; with `only`, that chip's. Raises when it can't tell: the check-in must not go
    on then."""
    for decision_id, row in await _unrecorded(checkin.id):
        if only is not None and row.id != only:
            continue
        verdict = await _became(row)
        if verdict is None or verdict.outcome is None:
            continue
        approved = await _approval(checkin, row) is not None
        await _record(**_entry(checkin, checkin.user_id_id, decision_id, row, _now(), approved=approved), outcome=verdict.outcome,
                      rule=verdict.rule, message=verdict.message[:MESSAGE_MAX], audit_id=verdict.audit_id)
        log.warning("autopilot_action_cut_off", team_id=checkin.team_id_id, proposal_id=row.id, kind=row.kind,
                    outcome=verdict.outcome, rule=verdict.rule, audit_id=verdict.audit_id, checkin_id=checkin.id)


async def _settle_ours(checkin: AiCheckin, proposal_id: int) -> None:
    """`settle_cut_off` by the run that is being cut off, of the chip it was sending. When it can't tell, a next run asks
    again."""
    try:
        await settle_cut_off(checkin, only=proposal_id)
    except Exception:
        log.exception("autopilot_cut_off_unsettled", team_id=checkin.team_id_id, checkin_id=checkin.id)


async def commit(user_id: int, checkin: AiCheckin, decision_id: int, proposal_id: int,
                 now: Optional[datetime] = None) -> Verdict:
    """What a check-in's change does under the team's levels: a review (nothing sent) unless every
    row the move counts under acts, or the user approved this very move on the ask the check-in runs,
    and then the chip held to the policy and sent. Never raises for
    the move itself: whatever happens is the verdict, which the decision carries."""
    async with _lock(checkin.team_id_id):
        return await _commit(user_id, checkin, decision_id, proposal_id, now or _now())


async def _commit(user_id: int, checkin: AiCheckin, decision_id: int, proposal_id: int, now: datetime) -> Verdict:
    team_id = checkin.team_id_id
    row = await _proposal(proposal_id)
    if row is None or proposals.team_of(row) != team_id:
        return Verdict(autonomy.REVIEW)
    autopilot = await _autopilot_row(team_id)
    event = autonomy.is_event(getattr(checkin, "kind", None))
    approved_at = await _approval(checkin, row)
    if approved_at is None and not autonomy.chip_acts(autopilot, row, event=event):
        return Verdict(autonomy.REVIEW)
    ai = autonomy.AI
    if row.state == proposals.SHADOW:
        if not await _promote(row.id, live_summary(row), now):
            return Verdict(autonomy.REVIEW, message="The move's day has started, so it stays logged")
        row = await _proposal(proposal_id)

    earlier = await _action_of(row.id)
    if earlier is not None:
        return Verdict(ai, earlier.outcome, earlier.rule, f"Already handled: {earlier.message}",
                       earlier.audit_id, earlier.id)
    if row.state != proposals.PROPOSED:
        return Verdict(ai, message=f"The chip is {row.state}, so Dime left it")

    team, league_info = await _team(team_id, user_id)
    if team is None:
        return Verdict(autonomy.REVIEW, message="The team is no longer the user's")
    base = _entry(checkin, user_id, decision_id, row, now, approved=approved_at is not None)

    verdict: Optional[Verdict] = None
    try:
        block = await blocked_by(team, league_info, row, autopilot, now, approved_at)
    except Exception as exc:          # a read the policy needs failed: nothing was sent
        outcome, rule, message = _classify(exc)
        verdict = Verdict(ai, outcome, rule, f"{message}; left as a chip for the user")
    else:
        if block is not None:
            verdict = Verdict(ai, BLOCKED, block[0], f"{block[1]}; left as a chip for the user")
    if verdict is None:
        try:
            message, audit_id = await _send(team, league_info, row, checkin)
            verdict = Verdict(ai, SENT, None, f"Sent by Dime: {message}", audit_id)
        except proposals.TakenOver:       # the move is that run's to make, and to record
            log.warning("autopilot_run_taken_over", team_id=team_id, proposal_id=row.id, checkin_id=checkin.id)
            return Verdict(ai, message="This check-in was started again, so nothing was sent")
        except asyncio.CancelledError:  # the check-in is out of time, or we are stopping, and the move may be on its way
            await asyncio.shield(_settle_ours(checkin, row.id))
            raise
        except Exception as exc:
            from services.moves.move_door import RosterWriteUnknown
            # An add ESPN may have made counts as made, here as after a restart. A pickup Restate may have is looked up
            # the same way: stored, it is sent, and if not it never will be
            unknown = isinstance(exc, RosterWriteUnknown) or (isinstance(exc, FlowsUnavailable) and exc.maybe_taken)
            named = await _proposal(row.id) if unknown else None
            verdict = await _became(named) if named is not None else None
            if unknown and row.kind == proposals.LANE and (row.action or {}).get("op") == "start":
                # Nothing says yet whether Restate has it: a chip the user sends too starts no second lane on the spot
                verdict = Verdict(ai, SENT, R_UNCONFIRMED, "Sent by Dime: a stream lane, but the scheduler didn't confirm it. If "
                                  "your lanes don't show it, the chip is still yours to send")
            if verdict is None:
                outcome, rule, message = _classify(exc)
                if outcome == FAILED and rule == "error":
                    log.exception("autopilot_send_failed", team_id=team_id, proposal_id=row.id)
                verdict = Verdict(ai, outcome, rule, f"{message}; left as a chip for the user")

    try:
        recorded = await _record(**base, outcome=verdict.outcome, rule=verdict.rule,
                                 message=verdict.message[:MESSAGE_MAX], audit_id=verdict.audit_id)
    except IntegrityError:          # the move is made all the same, and the verdict has to say so
        log.exception("autopilot_action_unrecorded", team_id=team_id, proposal_id=row.id, outcome=verdict.outcome)
        recorded = None
    log.info("autopilot_action", team_id=team_id, proposal_id=row.id, kind=row.kind, outcome=verdict.outcome,
             rule=verdict.rule, audit_id=verdict.audit_id, checkin_id=checkin.id)
    # The user's own move going wrong is no reason for Dime to stop itself
    paused = await _after(team, league_info, verdict, now) if verdict.outcome != SENT and approved_at is None else None
    return Verdict(ai, verdict.outcome, verdict.rule, verdict.message, verdict.audit_id,
                   recorded.id if recorded else None, paused)


# ------------------------------- what Dime reads ------------------------------- #


LIMITS_UNREAD = {"read": False, "note": "The league's add limits couldn't be read just now; ESPN still applies "
                                          "them to every move when it is sent"}


def league_limits(acq: Any) -> dict[str, Any]:
    """The league's own add limits as Dime reads them (get_automations): ESPN's settings off the board,
    which every add the team makes counts toward, the user's and the lanes' as well as Dime's. Either
    kind is a matchup total the team may use on any day; a per-game-day one is the limit for each of
    the matchup's days with games."""
    if acq is None or (acq.limit is None and acq.per_game_day is None):
        out: dict[str, Any] = {"read": True, "limit": None}
    else:
        out = {"read": True, "per": acq.per}
        if acq.per == "game_day":
            out["adds_per_game_day"] = acq.per_game_day
            out["days_with_games_this_matchup"] = acq.game_days
        out.update({"this_matchup": acq.limit, "team_adds_this_matchup": acq.matchup_used,
                    "left_this_matchup": matchup_room(acq),
                    "note": "Usable on any day of the matchup. Every add the team makes counts: the user's, "
                            "the lanes' and yours, and a pickup still scheduled takes one when it's made"})
    if acq is not None and acq.season_limit is not None:
        out["season_left"] = season_room(acq)
    return out


async def policy_view(team_id: int, autopilot: Any, league: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The rows Dime acts on, the policy and what Dime has used of it, for get_automations (DB reads
    only; `league` is the league's own limits, `league_limits`, which the caller read off the board)."""
    today = schedule_service.get_nba_today()
    week = schedule_service.get_current_matchup(today)
    used_today = await _adds_sent(team_id, today, today)
    used_week = await _adds_sent(team_id, week["start_date"], week["end_date"]) if week else 0
    recent = await _recent(team_id, 8)
    league = league or LIMITS_UNREAD
    policy: dict[str, Any] = {
        "adds_per_day": settings.autopilot_adds_per_day,
        "league_add_limits": league,
        "never_drops": "a player the user protected (listed under protected)",
    }
    return {
        "acting_on": autonomy.acting_rows(autopilot),
        "autopilot": autonomy.switch_on(autopilot),
        "policy": policy,
        "your_adds_today": used_today,
        "your_adds_this_matchup": used_week,
        "recent_actions": [{"date": a.nba_date.isoformat(), "kind": a.kind, "outcome": a.outcome, "rule": a.rule,
                            "message": a.message} for a in recent],
    }
