"""
One team's activity log (schemas/team_activity.py): what was done on the team, and by what,
newest first. The Home desk's team page reads it.

Nothing is stored for it: it is one pass over rows Court Vision already keeps for the team
(`_read`), merged by time under a few rules (`entries_of`, pure, so the rules are tested
without Postgres):

  * usr.roster_moves is every roster write. Its `source` says what made it: the desk (you),
    auto-lineup, late scratches, daily actions, Dime. A scheduled pickup's own writes are
    left out, since the pickup is the entry: every `scheduled` row, and any row a pickup
    names as its add/drop or its seat (a pickup Dime scheduled writes under `autopilot`). So
    are waiver claims, put in or taken back: only a pickup makes one.
  * A write is seeded as an in-flight failure and settled by services/moves/move_door.py. A row still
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

**ESPN's side** (the union with ESPN, step 1), only when the caller asks (`espn`): the moves
made on ESPN itself. ESPN keeps its own list of every roster move in the league
(services/leagues/espn_transactions.py), ours among them, since ESPN can't tell a move Court Vision
sent from one made in its app. So the team's part of that list is read for the window's days
(`_espn_side`) and split (`espn_split`):

  * A transaction is **ours** when roster writes of ours on the team, made within
    `JOIN_WINDOW` of it, make every move in it: the same player added or dropped, the same
    player moved to the same slot (and, for a lineup, on the same day). It is the record of
    those writes and is not listed: the write is the line. The writer sends one ESPN
    transaction per write, with the slots and the day as stored, so the two agree exactly;
    the writes are still taken together, so a transaction ESPN might file for two of them
    (a drop and the lineup move after it) is ours too. Only a write that went through
    counts. One that failed claims nothing: if ESPN has the move all the same (the answer
    was lost on the way back, or it was made again by hand), it is listed as ESPN's, next
    to our failure, which is what happened. A **claim that won** is ours when a pickup of the
    team's put it in: ESPN's row names the claim (`related_id`), and is made overnight, by ESPN.
  * ESPN's own **replay** of a lineup set ahead (`is_replay`) is nobody's move. When a day
    begins (3 AM ET) ESPN files the lineup set for it once more, timed that moment and under
    no day at all (day 0). The lineup is already in the log, as our write or as the ESPN
    move it was when it was set, so the replay is left out and counted. Seen on every one
    of the first real leagues read (2026-12-03): one a day on a team with lineups set ahead.
  * Anything else that went through (EXECUTED) is a move made on ESPN: one `espn` entry,
    timed when it was made and dated the day it counts for. A claim withdrawn, one that lost,
    a trade and anything else not seen yet are left out, and counted in the read's
    log line (`team_activity_espn`) so the next leagues show what else ESPN files.

Nothing of ESPN's is stored. ESPN's days are kept in memory for a while, the read has a
deadline, and a failed read costs only ESPN's side: the log is still the team's own rows,
with `espn_read` false. An ESPN move shows a lineup set ahead from the day it was made, so
the days up to `AHEAD_DAYS` past today are read too.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from pydantic import ValidationError

from services.leagues.owned_teams import OwnedTeamContext, sport_played
from cv_core.logging import get_logger
from cv_core.sports import NBA, Sport
from db.base import run_db
from schemas.common import ApiStatus
from schemas.team_activity import (
    ActivityCheckin,
    ActivityEmail,
    ActivityEntry,
    ActivityEspn,
    ActivityMove,
    ActivityWrite,
    TeamActivityData,
    TeamActivityResp,
)
from services.leagues.espn_transactions import Transaction
from services.moves.lineup_editor_service import _slot_name
from services.moves.move_door import IN_FLIGHT, Claim, ClaimBack
from services.moves.scheduled_pickup_service import to_schema as pickup_schema
from services.sports import SportFacts, facts_for
from services.moves.stream_lane_service import event_schema

log = get_logger(__name__)

DEFAULT_DAYS = 7
MAX_DAYS = 14
DEFAULT_LIMIT = 80
MAX_LIMIT = 200

# A write is seeded as an in-flight failure (IN_FLIGHT) and settled within seconds. Past this it
# never finished (a deploy, a crash), and the log says so rather than hiding it.
IN_FLIGHT_GRACE = timedelta(minutes=3)

SOURCE_BY = {"manual": "you", "auto": "auto_lineup", "availability": "late_scratch",
             "daily_actions": "daily_actions", "autopilot": "dime", "scheduled": "scheduled_pickup"}
PICKUP_SOURCE = "scheduled"
SHOWN_PICKUPS = ("executed", "skipped", "failed", "expired")
EMAIL_TYPES = ("lineup_alert", "auto_lineup")
MOVE_ACTIONS = ("start", "bench", "shift", "add", "drop")
APPLIED = ("applied", "applied_unverified")
CLAIMS = (Claim.kind, ClaimBack.kind)

# Per-table read caps: far above a team's fortnight, there so one odd team can't read forever
_ROWS = 400

# ESPN's side. A transaction is ours when our writes within this of it make its moves: our
# row is written just before the send and ESPN stamps the move when it lands, seconds later
JOIN_WINDOW = timedelta(minutes=2)
ESPN_HOW = {"FREEAGENT": "free_agent", "WAIVER": "waiver", "ROSTER": "roster", "FUTURE_ROSTER": "roster"}
ESPN_DONE = "EXECUTED"
# Days past today read for lineups set ahead on ESPN (they are filed under the day they are for)
AHEAD_DAYS = 6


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
    espn: Sequence[Transaction] = ()             # ESPN's own list for the team over the window, when asked
    espn_days: Mapping[int, date] = field(default_factory=dict)                # ESPN day -> its date
    sport: Sport = NBA                           # whose slots the moves name


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ------------------------------- the read ------------------------------- #


def _read(team_id: int, since: datetime, facts: SportFacts) -> Found:
    from db.models.autopilot import AiCheckin, AutopilotAction
    from cv_core.db.models.nba.players import Player
    from cv_core.db.models.notifications import NotificationLog
    from db.models.roster_moves import RosterMove
    from db.models.scheduled_pickups import ScheduledPickup
    from db.models.stream_lanes import StreamLane, StreamLaneEvent
    from services.dime.checkins import _tallies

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
    names = facts.named(sorted(espn_ids))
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
                 triggers=triggers, lanes=lanes, sport=facts.sport)


# ------------------------------- the rules (pure) ------------------------------- #


def _move(kind: str, raw: Mapping[str, Any], names: Mapping[int, tuple[Optional[int], str]],
          sport: Sport = NBA) -> Optional[ActivityMove]:
    espn_id = raw.get("player_id") if isinstance(raw.get("player_id"), int) else None
    known = names.get(espn_id) if espn_id is not None else None
    name = raw.get("name") or (known[1] if known else None) or (str(espn_id) if espn_id is not None else None)
    action = raw.get("action") if kind == "transaction" else (raw.get("role") or "shift")
    if name is None or action not in MOVE_ACTIONS:
        return None
    slots = ({"from_slot": _slot(raw.get("from_slot_id"), sport), "to_slot": _slot(raw.get("to_slot_id"), sport)}
             if kind == "lineup" else {})
    return ActivityMove(player_id=espn_id, nba_player_id=known[0] if known else None, name=name, action=action,
                        note=raw.get("note") if kind == "lineup" else None, **slots)


def _slot(slot_id: Any, sport: Sport) -> Optional[str]:
    return _slot_name(slot_id, sport) if isinstance(slot_id, int) else None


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


def _made_by(write: Any) -> set[tuple]:
    """What a write of ours did, as ESPN would record it: (add | drop, player), or
    (lineup, player, the slot he took)."""
    made: set[tuple] = set()
    for m in write.moves or []:
        if not isinstance(m, dict) or not isinstance(m.get("player_id"), int):
            continue
        if write.kind == "lineup":
            made.add(("lineup", m["player_id"], m.get("to_slot_id")))
        elif m.get("action") in ("add", "drop"):
            made.add((m["action"], m["player_id"]))
    return made


def is_ours(t: Transaction, writes: Sequence[Any], claims: Collection[str] = ()) -> bool:
    """Whether an ESPN transaction is the record of roster writes of ours, or of a claim of ours that won (the module's
    rule). `claims`: the ids of those our pickups put in."""
    if t.related_id is not None and t.related_id in claims:
        return True
    moves = {("lineup", i.player_id, i.to_slot_id) if i.kind == "lineup" else (i.kind, i.player_id)
             for i in t.items}
    if not moves:
        return False
    made: set[tuple] = set()
    for w in writes:
        if w.status not in APPLIED or w.kind in CLAIMS or abs(_aware(w.created_at) - t.at) > JOIN_WINDOW:
            continue
        period = getattr(w, "scoring_period_id", None)
        if w.kind == "lineup" and period is not None and period != t.scoring_period_id:
            continue
        made |= _made_by(w)
    return moves <= made


def is_replay(t: Transaction) -> bool:
    """ESPN's own replay of a lineup set ahead (the module's rule): filed as the day begins,
    under no day of the season. Every move made by someone is filed under the day it counts for."""
    return t.scoring_period_id < 1


def espn_split(found: Found) -> tuple[list[Transaction], int, dict[str, int]]:
    """ESPN's list for the team as: the moves made on ESPN itself (each gets a line), how many
    were ours, and what was left out, counted by `TYPE/STATUS` (a replay as `TYPE/STATUS/replay`)."""
    shown: list[Transaction] = []
    ours, left_out = 0, {}
    claims = {p.claim_id for p in found.pickups if p.claim_id}
    for t in found.espn:
        if t.status != ESPN_DONE or t.type not in ESPN_HOW or not t.items:
            key = f"{t.type or '?'}/{t.status or '?'}"
            left_out[key] = left_out.get(key, 0) + 1
        elif is_replay(t):
            key = f"{t.type}/{t.status}/replay"
            left_out[key] = left_out.get(key, 0) + 1
        elif is_ours(t, found.writes, claims):
            ours += 1
        else:
            shown.append(t)
    return shown, ours, left_out


def _espn_move(item: Any, names: Mapping[int, tuple[Optional[int], str]], sport: Sport = NBA) -> ActivityMove:
    known = names.get(item.player_id)
    if item.kind == "lineup":
        # Off the bench into a seat is a start, a seat to the bench a sit; IR and a trade of
        # seats stay a shift, which the slots say
        seats, bench = (item.from_slot_id, item.to_slot_id), sport.bench_slot_id
        action = ("shift" if None in seats or sport.ir_slot_id in seats or bench not in seats or seats[0] == seats[1]
                  else "start" if seats[0] == bench else "bench")
    else:
        action = item.kind
    return ActivityMove(player_id=item.player_id, nba_player_id=known[0] if known else None,
                        name=known[1] if known else str(item.player_id), action=action,
                        from_slot=_slot(item.from_slot_id, sport), to_slot=_slot(item.to_slot_id, sport))


def is_change(entry: ActivityEntry) -> bool:
    """Whether an entry is a move made or tried on the team: not a check-in, an email, a lane's own
    history, or an automation that found nothing to do."""
    return (entry.write is not None and entry.write.status != "noop") or entry.pickup is not None or entry.espn is not None


def entries_of(found: Found, *, now: datetime, limit: int = DEFAULT_LIMIT,
               changes: bool = False) -> tuple[list[ActivityEntry], bool]:
    """The team's log from its rows, newest first, and whether `limit` cut it. With `changes`, its
    changes alone, and `limit` counts those."""
    nba_ids = {espn_id: known[0] for espn_id, known in found.names.items() if known[0] is not None}
    # A pickup's own writes: the pickup is the entry
    of_pickups = {i for p in found.pickups for i in (p.audit_id, p.lineup_audit_id) if i}
    shown_pickups = [p for p in found.pickups if p.status in SHOWN_PICKUPS]
    shown_pickup_ids = {p.id for p in shown_pickups}

    out: list[Optional[ActivityEntry]] = []
    auto_by_day: dict[Any, ActivityWrite] = {}

    for w in found.writes:
        if w.source == PICKUP_SOURCE or w.kind in CLAIMS or w.id in of_pickups or w.source not in SOURCE_BY:
            continue
        at = _aware(w.created_at)
        in_flight = w.status == "failed" and w.error == IN_FLIGHT
        if in_flight and now - at < IN_FLIGHT_GRACE:
            continue
        moves = [m for m in (_move(w.kind, raw, found.names, found.sport) for raw in (w.moves or [])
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

    for t in espn_split(found)[0]:
        out.append(_entry(f"x:{t.id}", lambda: ActivityEntry(
            id=f"x:{t.id}", at=t.at, nba_date=found.espn_days.get(t.scoring_period_id), by="espn", kind="espn",
            espn=ActivityEspn(transaction_id=t.id, how=ESPN_HOW[t.type],
                              moves=[_espn_move(i, found.names, found.sport) for i in t.items]))))

    entries = [entry for entry in out if entry is not None and (not changes or is_change(entry))]
    entries.sort(key=lambda entry: (entry.at, entry.id), reverse=True)
    return entries[:limit], len(entries) > limit


# ------------------------------- ESPN's side ------------------------------- #


@dataclass(frozen=True)
class EspnSide:
    """ESPN's own list of the team's moves over the window, and whether all of it was read."""
    transactions: Sequence[Transaction] = ()
    days: Mapping[int, date] = field(default_factory=dict)
    read: bool = True


async def _espn_side(team: OwnedTeamContext, facts: SportFacts, *, since: datetime, now: datetime) -> Optional[EspnSide]:
    """The team's part of ESPN's transaction list for the window. None when the team has no
    ESPN side to read (another provider's, another season's). Never raises: whatever goes
    wrong costs ESPN's side only, and is said (`read` false)."""
    from services.leagues.owned_teams import load_owned_league_info
    from cv_core.nba_calendar import fantasy_day
    from schemas.common import FantasyProvider
    from services.leagues import espn_transactions, league_reader

    try:
        league_info = await load_owned_league_info(team)
        if league_info.provider != FantasyProvider.ESPN:
            return None
        bounds = facts.calendar.bounds()
        if int(league_info.year) != bounds.espn_year:
            return None
        if league_info.espn_team_id is None:
            # Learned on the team's first roster read; until then its moves can't be told apart
            log.info("team_activity_espn_no_team_id", team_id=team.team_id)
            return EspnSide(read=False)

        def period_on(day: date) -> int:
            return facts.steps(bounds.opening_night, facts.sport.lineup_day(day)) + 1

        today, last = period_on(fantasy_day(now)), period_on(bounds.regular_season_end)
        ahead = period_on(fantasy_day(now) + timedelta(days=AHEAD_DAYS))
        periods = range(max(1, period_on(fantasy_day(since))), min(ahead, last) + 1)
        listed, read = await espn_transactions.read_days(league_info, periods, today=today,
                                                         mark=await league_reader.mark(team.team_id))
        # A write just before the window's start isn't among the rows read, so a transaction in
        # the window's first minutes can't be told from ours: left out
        mine = [t for t in listed
                if t.team_id == league_info.espn_team_id and since + JOIN_WINDOW <= t.at <= now + JOIN_WINDOW]
        days = {p: facts.day_of(p) for p in {t.scoring_period_id for t in mine}}
        return EspnSide(transactions=mine, days=days, read=read)
    except Exception as exc:
        log.warning("team_activity_espn_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return EspnSide(read=False)


# ------------------------------- service ------------------------------- #


class TeamActivityService:

    @staticmethod
    async def for_team(team: OwnedTeamContext, *, days: int = DEFAULT_DAYS, limit: int = DEFAULT_LIMIT,
                       espn: bool = False, changes: bool = False, now: Optional[datetime] = None) -> TeamActivityResp:
        now = now or datetime.now(timezone.utc)
        since = now - timedelta(days=days)
        facts = facts_for(sport_played(team))
        rows = run_db("team_activity.read", _read, team.team_id, since, facts)
        side: Optional[EspnSide] = None
        if espn:
            found, side = await asyncio.gather(rows, _espn_side(team, facts, since=since, now=now))
        else:
            found = await rows
        if side is not None and side.transactions:
            unnamed = sorted({i.player_id for t in side.transactions for i in t.items} - set(found.names))
            names = await run_db("team_activity.espn_names", facts.named, unnamed) if unnamed else {}
            found = replace(found, espn=side.transactions, espn_days=side.days, names={**found.names, **names})
        if side is not None:
            shown, ours, left_out = espn_split(found)
            log.info("team_activity_espn", team_id=team.team_id, read=side.read, listed=len(side.transactions),
                     ours=ours, made_on_espn=len(shown), left_out=left_out)
        entries, more = entries_of(found, now=now, limit=limit, changes=changes)
        return TeamActivityResp(
            status=ApiStatus.SUCCESS,
            message="Team activity retrieved",
            data=TeamActivityData(team_id=team.team_id, as_of=now, since=since, entries=entries, more=more,
                                  espn_read=side.read if side is not None else None),
        )
