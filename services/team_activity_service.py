"""
One team's activity log (schemas/team_activity.py): what was done on the team, and by what,
newest first. The Home desk's team page reads it.

Nothing is stored for it and nothing is asked of a provider: it is one pass over rows Court
Vision already keeps for the team (`_read`), merged by time under a few rules (`entries_of`,
pure, so the rules are tested without Postgres):

  * usr.roster_moves is every roster write. Its `source` says what made it: the desk (you),
    auto-lineup, late scratches, daily actions, Dime. A scheduled pickup's own writes are
    left out, since the pickup is the entry: every `scheduled` row, and any row a pickup
    names as its add/drop or its seat (a pickup Dime scheduled writes under `autopilot`).
  * A write is seeded as an in-flight failure and settled by its write chain. A row still
    in flight after a few minutes never finished and is listed as that; a younger one is
    still being written and is not listed yet.
  * usr.scheduled_pickups: the ones that settled, bar the cancelled (cancelling is the
    user's own undo, or a lane's or Dime's change of plan, not something that ran).
  * usr.stream_lane_events: a lane's history bar its switches, which are their pickups;
    a `blocked` event that only repeats a pickup's failure is left out for the same reason.
  * usr.ai_checkins: Dime's check-ins on the team once they ended, with their calls counted.
    Read here directly, not through the AI desk's service, so a team's log reads the same
    whether or not the account has the AI desk today. A write Dime made carries the
    conversation of the check-in that made it (usr.autopilot_actions).
  * usr.notification_log: the lineup alert emails that went out. Auto-lineup's summary
    email is folded into that day's auto-lineup write.
  * A row the schema can't say (a status or a lane action added later) is left out and
    logged, so one such row never costs the team its whole log.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from pydantic import ValidationError

from api.deps import OwnedTeamContext
from core.logging import get_logger
from db.base import run_db
from schemas.common import ApiStatus
from schemas.team_activity import (
    ActivityCheckin,
    ActivityEmail,
    ActivityEntry,
    ActivityMove,
    ActivityWrite,
    TeamActivityData,
    TeamActivityResp,
)
from services.lineup_editor_service import _slot_name
from services.scheduled_pickup_service import to_schema as pickup_schema
from services.stream_lane_service import event_schema

log = get_logger(__name__)

DEFAULT_DAYS = 7
MAX_DAYS = 14
DEFAULT_LIMIT = 80
MAX_LIMIT = 200

# A write is seeded as an in-flight failure; its chain settles it within seconds. Past this it
# never finished (a deploy, a crash), and the log says so rather than hiding it.
IN_FLIGHT = "in_flight"
IN_FLIGHT_GRACE = timedelta(minutes=3)

SOURCE_BY = {"manual": "you", "auto": "auto_lineup", "availability": "late_scratch",
             "daily_actions": "daily_actions", "autopilot": "dime", "scheduled": "scheduled_pickup"}
PICKUP_SOURCE = "scheduled"
SHOWN_PICKUPS = ("executed", "skipped", "failed", "expired")
EMAIL_TYPES = ("lineup_alert", "auto_lineup")
MOVE_ACTIONS = ("start", "bench", "shift", "add", "drop")
APPLIED = ("applied", "applied_unverified")

# Per-table read caps: far above a team's fortnight, there so one odd team can't read forever
_ROWS = 400


@dataclass(frozen=True)
class Found:
    """The rows behind one team's log, as read. Every list is newest first."""
    writes: Sequence[Any] = ()
    pickups: Sequence[Any] = ()                  # every pickup touched in the window, any status
    lane_events: Sequence[Any] = ()
    checkins: Sequence[Any] = ()
    emails: Sequence[Any] = ()
    tallies: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)      # check-in id -> counts
    conversations: Mapping[int, int] = field(default_factory=dict)             # audit id -> conversation id
    names: Mapping[int, tuple[Optional[int], str]] = field(default_factory=dict)  # ESPN id -> (NBA id, name)
    triggers: Mapping[int, str] = field(default_factory=dict)                  # NBA id -> name
    lanes: Mapping[int, str] = field(default_factory=dict)                     # lane id -> whose spot it streams


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ------------------------------- the read ------------------------------- #


def _read(team_id: int, since: datetime) -> Found:
    from db.models.autopilot import AiCheckin, AutopilotAction
    from db.models.nba.players import Player
    from db.models.notifications import NotificationLog
    from db.models.roster_moves import RosterMove
    from db.models.scheduled_pickups import ScheduledPickup
    from db.models.stream_lanes import StreamLane, StreamLaneEvent
    from services.ai.checkins import _tallies

    writes = list(RosterMove.select()
                  .where((RosterMove.team == team_id) & (RosterMove.created_at >= since))
                  .order_by(RosterMove.created_at.desc(), RosterMove.id.desc()).limit(_ROWS))
    pickups = list(ScheduledPickup.select()
                   .where((ScheduledPickup.team == team_id) & (ScheduledPickup.updated_at >= since))
                   .order_by(ScheduledPickup.updated_at.desc(), ScheduledPickup.id.desc()).limit(_ROWS))
    lane_events = list(StreamLaneEvent.select(StreamLaneEvent)
                       .join(StreamLane)
                       .where((StreamLane.team == team_id) & (StreamLaneEvent.created_at >= since))
                       .order_by(StreamLaneEvent.created_at.desc(), StreamLaneEvent.id.desc()).limit(_ROWS))
    checkins = list(AiCheckin.select()
                    .where((AiCheckin.team_id == team_id) & (AiCheckin.started_at >= since)
                           & (AiCheckin.state != "running"))
                    .order_by(AiCheckin.started_at.desc(), AiCheckin.id.desc()).limit(_ROWS))
    # usr.notification_log keeps naive UTC times
    naive_since = since.astimezone(timezone.utc).replace(tzinfo=None)
    emails = list(NotificationLog.select()
                  .where((NotificationLog.team_id == team_id) & (NotificationLog.status == "sent")
                         & (NotificationLog.notification_type.in_(EMAIL_TYPES))
                         & (NotificationLog.sent_at >= naive_since))
                  .order_by(NotificationLog.sent_at.desc()).limit(_ROWS))

    dimes = [w.id for w in writes if w.source == "autopilot"]
    conversations: dict[int, int] = {}
    if dimes:
        for audit_id, conversation_id in (
                AutopilotAction.select(AutopilotAction.audit_id, AiCheckin.conversation_id)
                .join(AiCheckin, on=(AutopilotAction.checkin_id == AiCheckin.id))
                .where((AutopilotAction.team_id == team_id) & (AutopilotAction.audit_id.in_(dimes))
                       & (AiCheckin.conversation_id.is_null(False)))
                .tuples()):
            conversations[int(audit_id)] = int(conversation_id)

    espn_ids: set[int] = set()
    for w in writes:
        espn_ids.update(m["player_id"] for m in (w.moves or []) if isinstance(m.get("player_id"), int))
    for p in pickups:
        espn_ids.add(p.add_player_id)
        if p.drop_player_id:
            espn_ids.add(p.drop_player_id)
    for e in lane_events:
        espn_ids.update(i for i in (e.add_player_id, e.drop_player_id, e.projected_player_id) if i)
    names = ({r.espn_id: (r.id, r.name)
              for r in Player.select(Player.id, Player.espn_id, Player.name).where(Player.espn_id.in_(sorted(espn_ids)))}
             if espn_ids else {})
    trigger_ids = sorted({w.trigger_player_id for w in writes if w.trigger_player_id})
    triggers = ({r.id: r.name for r in Player.select(Player.id, Player.name).where(Player.id.in_(trigger_ids))}
                if trigger_ids else {})

    lane_ids = sorted({e.lane_id for e in lane_events} | {p.lane_id for p in pickups if p.lane_id})
    lanes = ({lane.id: lane.original_name
              for lane in StreamLane.select(StreamLane.id, StreamLane.original_name)
              .where((StreamLane.team == team_id) & (StreamLane.id.in_(lane_ids)))}
             if lane_ids else {})

    return Found(writes=writes, pickups=pickups, lane_events=lane_events, checkins=checkins, emails=emails,
                 tallies=_tallies([c.id for c in checkins]), conversations=conversations, names=names,
                 triggers=triggers, lanes=lanes)


# ------------------------------- the rules (pure) ------------------------------- #


def _move(kind: str, raw: Mapping[str, Any], names: Mapping[int, tuple[Optional[int], str]]) -> Optional[ActivityMove]:
    espn_id = raw.get("player_id") if isinstance(raw.get("player_id"), int) else None
    known = names.get(espn_id) if espn_id is not None else None
    name = raw.get("name") or (known[1] if known else None) or (str(espn_id) if espn_id is not None else None)
    action = raw.get("action") if kind == "transaction" else (raw.get("role") or "shift")
    if name is None or action not in MOVE_ACTIONS:
        return None
    slots = ({"from_slot": _slot(raw.get("from_slot_id")), "to_slot": _slot(raw.get("to_slot_id"))}
             if kind == "lineup" else {})
    return ActivityMove(player_id=espn_id, nba_player_id=known[0] if known else None, name=name, action=action,
                        note=raw.get("note") if kind == "lineup" else None, **slots)


def _slot(slot_id: Any) -> Optional[str]:
    return _slot_name(slot_id) if isinstance(slot_id, int) else None


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    return len(value) if isinstance(value, (list, tuple)) else 0


def _email(row: Any) -> ActivityEmail:
    try:
        data = json.loads(row.alert_data) if row.alert_data else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    outcome, reason = data.get("outcome"), data.get("reason")
    return ActivityEmail(type=row.notification_type, moves=_count(data.get("moves")),
                         unfilled=_count(data.get("unfilled")),
                         outcome=outcome if isinstance(outcome, str) else None,
                         reason=reason if isinstance(reason, str) else None)


def _entry(row_id: str, build: Callable[[], ActivityEntry]) -> Optional[ActivityEntry]:
    """One row as an entry. A row the schema doesn't know how to say (a status, a kind or a lane
    action added after this was written) is left out and logged: never the whole log for one row."""
    try:
        return build()
    except ValidationError as exc:
        log.warning("team_activity_row_skipped", row=row_id, errors=exc.error_count())
        return None


def entries_of(found: Found, *, now: datetime, limit: int = DEFAULT_LIMIT) -> tuple[list[ActivityEntry], bool]:
    """The team's log from its rows, newest first, and whether `limit` cut it."""
    nba_ids = {espn_id: known[0] for espn_id, known in found.names.items() if known[0] is not None}
    # A pickup's own writes: the pickup is the entry
    of_pickups = {i for p in found.pickups for i in (p.audit_id, p.lineup_audit_id) if i}
    shown_pickups = [p for p in found.pickups if p.status in SHOWN_PICKUPS]
    shown_pickup_ids = {p.id for p in shown_pickups}

    out: list[Optional[ActivityEntry]] = []
    auto_by_day: dict[Any, ActivityWrite] = {}

    for w in found.writes:
        if w.source == PICKUP_SOURCE or w.id in of_pickups or w.source not in SOURCE_BY:
            continue
        at = _aware(w.created_at)
        in_flight = w.status == "failed" and w.error == IN_FLIGHT
        if in_flight and now - at < IN_FLIGHT_GRACE:
            continue
        moves = [m for m in (_move(w.kind, raw, found.names) for raw in (w.moves or [])
                             if isinstance(raw, dict)) if m is not None]
        entry = _entry(f"w:{w.id}", lambda: ActivityEntry(
            id=f"w:{w.id}", at=at, nba_date=w.nba_date, by=SOURCE_BY[w.source], kind="write",
            conversation_id=found.conversations.get(w.id),
            write=ActivityWrite(audit_id=w.id, kind=w.kind, status=w.status, moves=moves,
                                error=w.error if w.status in ("rejected", "failed") else None,
                                trigger=found.triggers.get(w.trigger_player_id) if w.trigger_player_id else None)))
        if entry is None:
            continue
        if w.source == "auto" and w.status in APPLIED:
            auto_by_day.setdefault(w.nba_date, entry.write)     # newest first: the day's last applied write
        out.append(entry)

    for p in shown_pickups:
        by = "stream_lane" if p.lane_id else "dime" if p.made_by_autopilot else "scheduled_pickup"
        out.append(_entry(f"p:{p.id}", lambda: ActivityEntry(
            id=f"p:{p.id}", at=_aware(p.executed_at or p.updated_at), nba_date=p.nba_date, by=by, kind="pickup",
            spot=found.lanes.get(p.lane_id) if p.lane_id else None, pickup=pickup_schema(p, nba_ids))))

    statuses = {p.id: p.status for p in found.pickups}
    for e in found.lane_events:
        if e.action == "switch" or (e.action == "blocked" and e.pickup_id in shown_pickup_ids):
            continue
        out.append(_entry(f"l:{e.id}", lambda: ActivityEntry(
            id=f"l:{e.id}", at=_aware(e.created_at), nba_date=e.nba_date, by="stream_lane", kind="lane",
            spot=found.lanes.get(e.lane_id), lane_event=event_schema(e, statuses, nba_ids))))

    for c in found.checkins:
        if c.state == "running":
            continue
        t = found.tallies.get(c.id) or {}
        out.append(_entry(f"c:{c.id}", lambda: ActivityEntry(
            id=f"c:{c.id}", at=_aware(c.finished_at or c.started_at), nba_date=c.nba_date, by="dime", kind="checkin",
            conversation_id=c.conversation_id_id,
            checkin=ActivityCheckin(checkin_id=c.id, kind=c.kind, state=c.state, manual=bool(c.manual),
                                    reason=c.reason, decisions=int(t.get("decisions", 0)),
                                    changes=int(t.get("changes", 0)), sent=int(t.get("sent", 0))))))

    for n in found.emails:
        if n.notification_type not in EMAIL_TYPES or n.status != "sent":
            continue
        if n.notification_type == "auto_lineup" and n.notification_date in auto_by_day:
            auto_by_day[n.notification_date].emailed = True
            continue
        out.append(_entry(f"e:{n.id}", lambda: ActivityEntry(
            id=f"e:{n.id}", at=_aware(n.sent_at or n.created_at), nba_date=n.notification_date,
            by="auto_lineup" if n.notification_type == "auto_lineup" else "alerts", kind="email", email=_email(n))))

    entries = [entry for entry in out if entry is not None]
    entries.sort(key=lambda entry: (entry.at, entry.id), reverse=True)
    return entries[:limit], len(entries) > limit


# ------------------------------- service ------------------------------- #


class TeamActivityService:

    @staticmethod
    async def for_team(team: OwnedTeamContext, *, days: int = DEFAULT_DAYS, limit: int = DEFAULT_LIMIT,
                       now: Optional[datetime] = None) -> TeamActivityResp:
        now = now or datetime.now(timezone.utc)
        since = now - timedelta(days=days)
        found = await run_db("team_activity.read", _read, team.team_id, since)
        entries, more = entries_of(found, now=now, limit=limit)
        return TeamActivityResp(
            status=ApiStatus.SUCCESS,
            message="Team activity retrieved",
            data=TeamActivityData(team_id=team.team_id, as_of=now, since=since, entries=entries, more=more),
        )
