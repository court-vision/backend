"""
Dime's check-ins, in shadow (usr.autopilot / usr.ai_checkins, migration 0042;
the Dime autopilot plan, step 3).

A check-in is a turn Dime starts itself. Its kinds, each about one fantasy day
(US Eastern, turning at 3 AM like ESPN's):

- **morning**, 9 AM ET on a day of the season: what the automations will do
  today (auto-lineup's fill, the lanes' next pickups, the scheduled pickups),
  judged one by one, and any move none of them makes;
- **weekly**, the morning check-in of a matchup's first day, with the week's
  preview (the opponent, the race) and a retro of last week's calls;
- **pre_lock**, shortly before the day's first tip: the lineup after the fill and
  the late-scratch check, one call on it;
- **night**, 6 AM ET the next day, once the box scores and the nightly move
  ledger are in: how the day's calls went, and what that teaches;
- **event**, when a verdict changes or news lands about a player on the roster
  (services/dime/events.py; the plan's step 6): not on the clock, and not a slot,
  so a team can have several a day, within their own cap;
- **ask**, something the user asked Dime to do at a time (services/dime/asks.py; the
  Dime desk redesign's step 2): run at that time with the user's words as its brief,
  on a team whose check-ins are off too. Its proposals are live chips rather than
  shadow ones: what it commits on an automation at AI is sent, and anything else
  waits for the user to send.

A pre-lock, night or event check-in runs only when there is something to decide (James, 2026-12-31: "Skip
quiet check-ins"). The decision graph reads its board first (`_screen`; services/dime/checkin_graph_runs.py), and
when every question on it was in front of Claude already, that morning or since, the check-in ends as `skipped`
(QUIET) without a turn: no conversation, no cost, and no place in the day's cap. The news it took stays with it,
for the next one that runs to hear of, and the morning goes over the day's calls when the night follow-up was
skipped. The morning, the weekly, an ask, and one the user starts always run, and so does any the graph can't
say it of.

Each runs once per team, kind and day (claimed by inserting its row), inside a
window; a window that closes before the check-in could run leaves it `missed`
(never one that closed before the team's autopilot was switched on). The user can
also run one now from the AI desk.

When. Each switched-on team holds its next look on its row (usr.autopilot.next_checkin_at), and a
running check-in the time it counts as dead (usr.ai_checkins.stale_at). The team's Team object on
Restate (services/steps/team_flow.py) has a timer for the sooner of the two, and looks at once when a verdict
or news comes in, when a check-in ends, when check-ins are switched on and when the schedule changes. The
look (`run_due`) starts the check-in that is due, records the windows that closed as missed, gives
waiting events their turn, and writes the next look (`next_look`): when the next check-in it hasn't had
opens, or, when one is due while another runs on the team, that one's stale time (a check-in that ends
tells the Team object, so that look comes sooner, and the team's Ask object, services/steps/ask_flow.py). A
check-in runs as a step of a durable flow of its own (services/steps/checkin_flow.py): one whose process dies is
run again at once, told what it had done, and one that no run finishes is failed by the look at its stale time.

A check-in is an ordinary agent turn (services/dime/agent.py) with its own
conversation (kind `checkin`), the server's brief as its message, the board read for it
before its first step (services/dime/checkin_board.py; an ask reads what it needs), the tools a check-in uses (`log_decision` added) and bounds, and its spend on the
autopilot line (services/dime/spend.py). In shadow nothing reaches ESPN: its proposals are stored
`shadow`, and every call it makes is a decision (services/dime/decisions.py) the
user marks agree or disagree.

What Dime may do itself on the team is its automation levels (services/moves/autonomy.py;
the plan's step 5): while no automation Dime acts on is at AI (the default) a check-in
is step 3's shadow; otherwise its brief says which automations are at AI, and a change
it logs on them is sent (services/dime/acting.py). The Check-ins row is this switch: on while the team isn't paused.

Every check-in takes the team's pending events when it starts (events.take), so
a scheduled one about to run lists them in its brief rather than another turn
starting for them. Events come in only for a team whose Late scratches row is at
AI (or with autopilot on); anywhere else there are none.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic, time as wall_clock
from typing import Any, Optional, Sequence

from peewee import JOIN, fn

from core import locks, shared_state
from cv_core.errors import AppError, AuthorizationError, ConflictError, NotFoundError, ServiceUnavailableError
from cv_core.logging import get_logger
from cv_core.nba_calendar import fantasy_day
from core.settings import settings
from db.base import db, db_operation
from db.models.ai_conversations import AiProposal
from db.models.autopilot import AiAsk, AiCheckin, AiDecision, Autopilot, AutopilotAction
from cv_core.db.models.nba.games import FANTASY_SEASON_TYPES, Game
from cv_core.db.models.teams import Team
from cv_core.db.saved_teams import plays
from cv_core.sports import NBA
from schemas.common import ApiStatus
from schemas.flows import CheckinAnswer
from cv_core import schedule_service
from services.moves import automation_settings
from services.dime import agent, conversations, spend
from services.moves import autonomy, levels
from services.dime.checkin_graph import Board
from services.dime.tools import CHECKIN_BOARD_NAME, ToolContext, ToolOutcome, in_eastern, run_tool
from services.moves.scheduled_pickup_service import et_at

MORNING, WEEKLY, PRE_LOCK, NIGHT = "morning", "weekly", "pre_lock", "night"
# What the schedule (and Run now) can start; an event check-in starts only for its events
KINDS = (MORNING, WEEKLY, PRE_LOCK, NIGHT)
EVENT = "event"
# The user's ask, run at its time (services/dime/asks.py): a manual check-in, so outside the slots and the
# schedule's daily cap
ASK = "ask"
RUNNING, DONE, FAILED, MISSED, SKIPPED = "running", "done", "failed", "missed", "skipped"
# States that count toward the day's cap: a check-in that ran (or is running)
_RAN = (RUNNING, DONE, FAILED)
# The check-ins that run only when there is something new to decide, and why one of them was skipped
QUIETABLE = frozenset({PRE_LOCK, NIGHT, EVENT})
QUIET = "nothing_new"
# How long finding that out may take, before the check-in just runs
_SCREEN_FOR = timedelta(seconds=60)

# The windows, in Eastern time
MORNING_AT, MORNING_CLOSES_AT = time(9), time(14)
# Pre-lock runs after the fill has written the day's lineup (its window opens well before
# the tip and closes a quarter hour before it) and before the tip locks the first players
PRE_LOCK_LEAD, PRE_LOCK_CLOSES = timedelta(minutes=45), timedelta(minutes=10)
# The night follow-up waits for the nightly move ledger (rebuilt in the small hours)
NIGHT_AT, NIGHT_CLOSES_AT = time(6), time(12)
# A manual run before this long ahead of the first tip is a morning one; after it, pre-lock
_MANUAL_PRE_LOCK = timedelta(hours=2)
# A check-in still `running` this long past its turn's own deadline died with its process
_STALE_MARGIN = timedelta(minutes=10)
# How often a check-in is begun at most. One that is cut off twice may well be what stops its process
_RUNS = 2
# How far ahead a team's next look is sought (`next_look`): past the longest stretch of days without a
# check-in in a season (the All-Star break keeps its mornings). Past it, the look waits for the next game.
LOOK_DAYS = 14
# A check-in that is due but didn't start on a free team (its start failed) is looked at again this soon
_RETRY = timedelta(minutes=1)

LABELS = {MORNING: "Morning check-in", WEEKLY: "Weekly check-in", PRE_LOCK: "Pre-lock check-in",
          NIGHT: "Night follow-up", EVENT: "Event check-in", ASK: "Your ask"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ------------------------------- the schedule ------------------------------- #


@dataclass(frozen=True)
class Slot:
    """One check-in a team is owed: its kind, the day it is about, and its window (UTC)."""

    kind: str
    nba_date: date
    due_at: datetime
    closes_at: datetime


def slots_for(today: date, tip_today: Optional[time], tip_yesterday: Optional[time],
              matchup_start: Optional[date]) -> list[Slot]:
    """The check-ins of the fantasy day `today`, in the order they fall due: the night follow-up
    on yesterday's games, the morning (weekly on a matchup's first day), and pre-lock. Morning
    needs the season (`matchup_start` is the current matchup's first day), the other two a day
    with games; morning closes before pre-lock opens."""
    out: list[Slot] = []
    if tip_yesterday is not None:
        out.append(Slot(NIGHT, today - timedelta(days=1), et_at(today, NIGHT_AT), et_at(today, NIGHT_CLOSES_AT)))
    tip = et_at(today, tip_today) if tip_today is not None else None
    if matchup_start is not None:
        due, closes = et_at(today, MORNING_AT), et_at(today, MORNING_CLOSES_AT)
        if tip is not None:
            closes = min(closes, tip - PRE_LOCK_LEAD)
        if closes > due:
            out.append(Slot(WEEKLY if matchup_start == today else MORNING, today, due, closes))
    if tip is not None:
        out.append(Slot(PRE_LOCK, today, tip - PRE_LOCK_LEAD, tip - PRE_LOCK_CLOSES))
    return sorted(out, key=lambda s: s.due_at)


def standing(slot: Slot, now: datetime, active_since: datetime) -> Optional[str]:
    """`due` inside its window, `missed` past it, None before it opens or when it closed before the
    team's autopilot was switched on (or resumed)."""
    if now < slot.due_at or slot.closes_at <= active_since:
        return None
    return "due" if now < slot.closes_at else "missed"


def default_kind(now: datetime, today: date, tip_today: Optional[time], matchup_start: Optional[date]) -> str:
    """What a manual run is when the user doesn't say: by the clock against today's first tip."""
    if tip_today is not None:
        tip = et_at(today, tip_today)
        if now >= tip:
            return NIGHT
        if now >= tip - _MANUAL_PRE_LOCK:
            return PRE_LOCK
    return WEEKLY if matchup_start == today else MORNING


def day_of(kind: str, today: date) -> date:
    """The day a check-in of `kind` started today is about: the night follow-up is yesterday's."""
    return today - timedelta(days=1) if kind == NIGHT else today


@dataclass(frozen=True)
class Calendar:
    """What the schedule needs about the days around `today` (the first tips of the days it read)."""

    today: date
    tips: dict[date, time]
    matchup_start: Optional[date]

    def slots(self, day: Optional[date] = None) -> list[Slot]:
        d = day or self.today
        start = self.matchup_start
        if d != self.today:
            current = schedule_service.get_current_matchup(d)
            start = current["start_date"] if current else None
        return slots_for(d, self.tips.get(d), self.tips.get(d - timedelta(days=1)), start)

    def upcoming(self, now: datetime, days: int = LOOK_DAYS) -> list[Slot]:
        """Every check-in from yesterday's through `days` ahead whose window is still open at `now`, in
        the order they fall due (the calendar must have read the tips that far: `calendar(now, days)`)."""
        out: list[Slot] = []
        for n in range(-1, days + 1):
            out += self.slots(self.today + timedelta(days=n))
        return sorted((s for s in out if s.closes_at > now), key=lambda s: s.due_at)


@db_operation("ai.checkin_tips")
def _tips(days: list[date]) -> dict[date, time]:
    rows = (Game.select(Game.game_date, fn.MIN(Game.start_time_et))
            .where(Game.game_date.in_(days), Game.start_time_et.is_null(False),
                   # Fantasy games only: no check-in on an All-Star, preseason or playoff day. A game not
                   # yet labelled counts, as Game.in_season and PlayerGameStats.for_fantasy() keep it.
                   Game.season_type.in_(FANTASY_SEASON_TYPES) | Game.season_type.is_null())
            .group_by(Game.game_date)
            .tuples())
    return {d: t for d, t in rows if t is not None}


@db_operation("ai.checkin_next_game_day")
def _next_game_day(after: date) -> Optional[date]:
    """The first day after `after` with a fantasy game, if the schedule holds one."""
    return (Game.select(fn.MIN(Game.game_date))
            .where(Game.game_date > after, Game.start_time_et.is_null(False),
                   Game.season_type.in_(FANTASY_SEASON_TYPES) | Game.season_type.is_null())
            .scalar())


async def calendar(now: datetime, ahead: int = 1) -> Calendar:
    """The schedule around the fantasy day of `now`, with the first tips through `ahead` days on."""
    today = fantasy_day(now)
    tips = await _tips([today + timedelta(days=n) for n in range(-2, ahead + 1)])
    current = schedule_service.get_current_matchup(today)
    return Calendar(today=today, tips=tips, matchup_start=current["start_date"] if current else None)


# ------------------------------- the rows ------------------------------- #


def allowed(team_id: int, user_id: int) -> bool:
    """A team Dime may run on: any team of an account with CV AI access (its owner on
    AI_AGENT_USER_IDS), since 2026-11-15; the team's own switch and rows say what Dime does there.
    Callers pass the team's owner (ownership is checked where the team is looked up)."""
    return user_id in settings.ai_agent_user_ids


@db_operation("ai.autopilot_live")
def _live(team_id: int) -> Optional[Autopilot]:
    """The team's autopilot row while check-ins are on and the user who switched them on still owns it."""
    return (Autopilot.select(Autopilot)
            .join(Team, on=((Autopilot.team_id == Team.team_id) & (Autopilot.user_id == Team.user_id)))
            .where(Autopilot.team_id == team_id, Autopilot.paused_at.is_null())
            .first())


@db_operation("ai.checkin_taken")
def _taken(team_id: int, days: list[date]) -> set[tuple[str, date]]:
    """The slots of `days` this team already has a row for (run, missed or skipped)."""
    return set(AiCheckin.select(AiCheckin.kind, AiCheckin.nba_date)
               .where(AiCheckin.team_id == team_id, AiCheckin.nba_date.in_(days), AiCheckin.manual == False)  # noqa: E712
               .tuples())


@db_operation("ai.checkin_busy")
def _busy(team_id: int) -> bool:
    return AiCheckin.select().where(AiCheckin.team_id == team_id, AiCheckin.state == RUNNING).exists()


@db_operation("ai.checkin_running")
def running_on(team_id: int) -> Optional[AiCheckin]:
    """The check-in running on the team, if one is (one at a time: ai_checkins_one_running_uq)."""
    return AiCheckin.select().where(AiCheckin.team_id == team_id, AiCheckin.state == RUNNING).first()


@db_operation("ai.checkin_ran_since")
def _ran_since(team_id: int, since: datetime, *, scheduled_only: bool = False) -> int:
    """Check-ins that ran (or are running) on the team since `since`; with `scheduled_only`, not
    counting the ones the user ran from the desk."""
    query = AiCheckin.select().where(AiCheckin.team_id == team_id, AiCheckin.started_at >= since,
                                     AiCheckin.state.in_(_RAN))
    if scheduled_only:
        query = query.where(AiCheckin.manual == False)  # noqa: E712
    return query.count()


@db_operation("ai.checkin_run_times")
def _run_times(team_id: int, since: datetime) -> list[datetime]:
    """When each check-in Dime started itself since `since` (desk runs don't count, as at a look):
    an event kick weighs which of them are still inside the day before each check-in it must leave
    room for."""
    return [at for (at,) in AiCheckin.select(AiCheckin.started_at)
            .where(AiCheckin.team_id == team_id, AiCheckin.started_at >= since, AiCheckin.state.in_(_RAN),
                   AiCheckin.manual == False)  # noqa: E712
            .tuples()]


@db_operation("ai.checkin_claim")
def _claim(team_id: int, user_id: int, kind: str, nba_date: date, due_at: datetime, *, manual: bool,
           now: datetime, state: str = RUNNING, reason: Optional[str] = None) -> Optional[int]:
    """Insert the check-in's row; None when a scheduled one already has its slot (another look
    claimed it), or when the team already has one running (the unique index makes that check atomic,
    whatever an earlier read said). A manual run is outside the one-per-slot rule only."""
    return (AiCheckin.insert(team_id=team_id, user_id=user_id, kind=kind, nba_date=nba_date, manual=manual,
                             due_at=due_at, state=state, reason=reason, started_at=now,
                             finished_at=None if state == RUNNING else now,
                             stale_at=_stale_at(now) if state == RUNNING else None, runs=0)
            .on_conflict_ignore()
            .execute())


def _stale_at(now: datetime) -> datetime:
    """When a check-in that runs from `now` is failed as stale: its process died, and no other took it up
    (services/steps/team_flow.py)."""
    return now + timedelta(seconds=settings.autopilot_checkin_timeout_seconds) + _STALE_MARGIN


@db_operation("ai.checkin_begin")
def _begin(checkin_id: int, now: datetime) -> Optional[AiCheckin]:
    """Count a run of the check-in, and give it the time a whole one may take. None when it has ended."""
    return next(iter(AiCheckin.update(runs=fn.COALESCE(AiCheckin.runs, 0) + 1, stale_at=_stale_at(now))
                     .where(AiCheckin.id == checkin_id, AiCheckin.state == RUNNING)
                     .returning(AiCheckin).execute()), None)


@db_operation("ai.checkin_attach")
def _attach(checkin_id: int, conversation_id: int) -> None:
    AiCheckin.update(conversation_id=conversation_id).where(AiCheckin.id == checkin_id).execute()


@db_operation("ai.checkin_events")
def _events_of(checkin_id: int) -> list[Any]:
    """The events the check-in took (events.take), as they came in."""
    from services.dime import events
    return events.of_checkins([checkin_id]).get(checkin_id, [])


@db_operation("ai.checkin_calls")
def _calls_so_far(checkin_id: int) -> list[str]:
    """What a check-in that was cut off had decided, a line for each call, with what became of its move."""
    from services.dime import acting
    done = {a.proposal_id_id: a for a in AutopilotAction.select().where(AutopilotAction.checkin_id == checkin_id)}
    rows = (AiDecision.select(AiDecision, AiProposal)
            .join(AiProposal, JOIN.LEFT_OUTER, on=(AiDecision.proposal_id == AiProposal.id), attr="chip")
            .where(AiDecision.checkin_id == checkin_id).order_by(AiDecision.id))
    lines = []
    for row in rows:
        became = ""
        if row.proposal_id_id is not None:
            action = done.get(row.proposal_id_id)
            if action is not None and action.rule == acting.R_UNCONFIRMED:
                became = " (went to ESPN, whose answer never came: it counts as made)"
            elif row.chip.state == "sent":
                became = " (sent)"
            elif action is not None:
                became = f" (not sent, {action.outcome}: {action.message})"
            elif row.chip.state == "shadow":
                became = " (logged, not sent)"
            else:       # left as a chip, or cut off while it was sent: only the roster can say which
                became = " (no record that it was sent: check the roster)"
        lines.append(f"- {row.call}: {row.summary}{became}")
    return lines


@db_operation("ai.checkin_drop")
def _drop(checkin_id: int) -> None:
    """A claimed check-in that never started its turn (its ask was cancelled or taken meanwhile) goes
    again, so it leaves no row."""
    AiCheckin.delete().where(AiCheckin.id == checkin_id, AiCheckin.state == RUNNING,
                             AiCheckin.conversation_id.is_null()).execute()


@db_operation("ai.checkin_settle")
def _settle(checkin_id: int, state: str, reason: Optional[str], turn_id: Optional[int], cost: int,
            now: datetime, *, run: int = 0) -> None:
    """Close a check-in with its turn. One the sweep already called stale is closed all the same:
    the turn finished after all. One that a later run than `run` has taken over is that run's to close."""
    (AiCheckin.update(state=state, reason=reason, turn_id=turn_id, cost_micros=cost, finished_at=now)
     .where(AiCheckin.id == checkin_id, AiCheckin.state.in_([RUNNING, FAILED]),
            fn.COALESCE(AiCheckin.runs, 0) <= run)
     .execute())


@db_operation("ai.checkin_sweep")
def _sweep(team_id: int, before: datetime, now: datetime) -> list[int]:
    # Past its stale time; one claimed before the times were written (migration 0070) by its start
    stale = (AiCheckin.stale_at <= now) | (AiCheckin.stale_at.is_null() & (AiCheckin.started_at < before))
    swept = (AiCheckin.update(state=FAILED, reason="stale", finished_at=now)
             .where(AiCheckin.team_id == team_id, AiCheckin.state == RUNNING, stale)
             .returning(AiCheckin.id))
    return [row.id for row in swept.execute()]


def _stale_before(now: datetime) -> datetime:
    return now - timedelta(seconds=settings.autopilot_checkin_timeout_seconds) - _STALE_MARGIN


async def sweep_team(team_id: int, now: datetime) -> list[int]:
    """Fail the team's check-in still running past its stale time (its turn's timeout and a margin): its
    process died (a restart), and it would hold the team's asks and check-ins for good. Before a look at
    the team's check-ins (services/steps/team_flow.py) or its asks (services/dime/asks.py), and before one the user
    starts: the check-ins it failed. The caller goes on with its own and tells the others."""
    return await _sweep(team_id, _stale_before(now), now)


@db_operation("ai.checkin_get")
def _get(checkin_id: int) -> Optional[AiCheckin]:
    return AiCheckin.get_or_none(AiCheckin.id == checkin_id)


@db_operation("ai.checkin_of_conversation")
def _of_conversation(conversation_id: int, user_id: int) -> Optional[AiCheckin]:
    return (AiCheckin.select()
            .where(AiCheckin.conversation_id == conversation_id, AiCheckin.user_id == user_id)
            .first())


@db_operation("ai.checkins_list")
def _list(user_id: int, team_id: Optional[int], limit: int) -> tuple[list[AiCheckin], dict[int, dict[str, Any]]]:
    query = AiCheckin.select().where(AiCheckin.user_id == user_id)
    if team_id is not None:
        query = query.where(AiCheckin.team_id == team_id)
    rows = list(query.order_by(AiCheckin.started_at.desc(), AiCheckin.id.desc()).limit(limit))
    return rows, _tallies([r.id for r in rows])


def _tallies(checkin_ids: list[int]) -> dict[int, dict[str, int]]:
    out: dict[int, dict[str, int]] = {}
    if not checkin_ids:
        return out
    for d in (AiDecision.select(AiDecision.checkin_id, AiDecision.call, AiDecision.verdict)
              .where(AiDecision.checkin_id.in_(checkin_ids))):
        t = out.setdefault(d.checkin_id_id, {"decisions": 0, "changes": 0, "agree": 0, "disagree": 0, "sent": 0})
        t["decisions"] += 1
        t["changes"] += d.call == "change"
        if d.verdict in ("agree", "disagree"):
            t[d.verdict] += 1
    # The moves it sent on its own (the acting step)
    for cid, n in (AutopilotAction.select(AutopilotAction.checkin_id, fn.COUNT(AutopilotAction.id))
                   .where(AutopilotAction.checkin_id.in_(checkin_ids), AutopilotAction.outcome == "sent")
                   .group_by(AutopilotAction.checkin_id).tuples()):
        if cid in out:
            out[cid]["sent"] = int(n)
    # What it was told came in (the events step), on the tally under `events`
    from services.dime import events
    for cid, rows in events.of_checkins(checkin_ids).items():
        out.setdefault(cid, {"decisions": 0, "changes": 0, "agree": 0, "disagree": 0, "sent": 0})
        out[cid]["events"] = [events.event_view(e) for e in rows]
    return out


@db_operation("ai.checkin_tally")
def _tally(checkin_id: int) -> dict[str, Any]:
    return _tallies([checkin_id]).get(checkin_id, {})


@db_operation("ai.autopilot_teams")
def _autopilot_teams(user_id: int, team_ids: Optional[list[int]] = None) -> list[tuple[int, Optional[Autopilot]]]:
    """The user's teams (among `team_ids`, when given), each with its autopilot row (None when never
    switched on)."""
    if team_ids is not None and not team_ids:
        return []
    query = Team.select(Team.team_id).where((Team.user_id == user_id) & plays(NBA))       # all Dime can run
    if team_ids is not None:
        query = query.where(Team.team_id.in_(team_ids))
    owned = [t for (t,) in query.order_by(Team.team_id).tuples()]
    rows = {r.team_id_id: r for r in Autopilot.select().where(Autopilot.team_id.in_(owned))} if owned else {}
    return [(t, rows.get(t)) for t in owned]


@db_operation("ai.autopilot_row")
def _autopilot_row(team_id: int) -> Optional[Autopilot]:
    return Autopilot.get_or_none(Autopilot.team_id == team_id)


async def _set_autopilot(team_id: int, user_id: int, on: bool, now: datetime) -> Autopilot:
    """Check-ins on (started, or resumed) or off (paused): the Check-ins row (services/moves/levels.py)."""
    return await levels.apply(team_id, user_id, levels.Change(checkins=on), now)


@db_operation("ai.owned_team_id")
def _owns(team_id: int, user_id: int) -> bool:
    return Team.select().where(Team.team_id == team_id, Team.user_id == user_id, plays(NBA)).exists()


# ------------------------------- the brief ------------------------------- #


def title_of(kind: str, nba_date: date) -> str:
    return f"{LABELS[kind]} · {nba_date.strftime('%a %b')} {nba_date.day}"


_SHADOW = (
    "You run it in shadow: nothing you do reaches ESPN. propose_lineup and propose_move check a change and "
    "keep it as what you would have done (the user can't send it); log_decision records each call you make, "
    "holds included. The user isn't here while you work: they read this conversation later and mark each "
    "call agree or disagree."
)

# A change to an automation's plan is a chip too (Dime's steering, the plan's step 4): steer it with
# holds, or change the lane or the pickup, and cite that
_REVIEW_STEER = (
    "- Judge each automation's plan: auto-lineup's fill (`tonight`), each lane's next decision, each scheduled "
    "pickup, and your own holds (`automations`). Log one decision for each, a hold when you'd keep it. "
    "For a lineup or roster change, propose it first and cite the proposal. To change what an automation "
    "does, steer it rather than work around it: steer holds (keep, block, override, pin, or clear one "
    "that no longer fits), set_lane, or cancel_pickup, and cite that chip.\n"
)
_REVIEW = (
    _REVIEW_STEER +
    "- Tonight's `swaps` are bench players expected to outscore a starter: the fill leaves them, since it only "
    "replaces a starter with no game. Propose the ones worth making as one lineup.\n"
    "- Then the add or drop no automation makes: `pickups` against `drops` and the adds left, with your playbook's "
    "checks on both players' cards. Log it as a change with automation none, or log that you'd stand pat.\n"
    "- remember what the follow-up should check (a thesis, a player to watch), with a recheck day."
)

_STEPS = {
    MORNING: "Go through the day from the board:\n" + _REVIEW,
    WEEKLY: (
        "It's the matchup's first day, so this is the week's check-in:\n"
        "- Last week, from `decisions`, `moves` and `night`: which of your calls were right, and which moves "
        "paid.\n"
        "- The race: get_league for the standings when the plan turns on them. Set the week's plan (where to "
        "stream, which categories or how many adds to spend) and remember it as a plan, revising last week's.\n" +
        _REVIEW
    ),
    PRE_LOCK: (
        "The first game tips soon:\n"
        "- `tonight` has what auto-lineup would still do, IR's moves and the `swaps` that would raise tonight's "
        "expected points; `automations` what it wrote today and any late-scratch swap.\n"
        "- Log one lineup decision: hold if the lineup is right, or propose_lineup the change and cite it.\n"
        "- Log another call only if something changed since the morning (a scratch, a lane's pickup that "
        "no longer fits)."
    ),
    NIGHT: (
        "Follow up on that day's games from the board:\n"
        "- For each call in `decisions`, say whether it was right and why, against `night` and `moves`. A "
        "disagree from the user is a call to learn from too: read why if they said. A call on a player with no "
        "box score for that day, there or on his card, is left unjudged.\n"
        "- remember a lesson only when several cases point the same way, naming them; revise a note the "
        "night proved wrong.\n"
        "- Log a decision only for something that needs a call now."
    ),
    EVENT: (
        "Something came in about players on the team (listed above; each has a card in the board's `players`). "
        "Decide whether anything should change now:\n"
        "- get_player_news only when the news on his card isn't enough to say what changes.\n"
        "- If he is out and in a starting slot, or cleared and on the bench while a worse player starts, "
        "propose_lineup the change, unless the fill (`tonight`) or the late-scratch check already makes it. For a "
        "later day, get_lineup reads that day's board.\n"
        "- If he will miss more than that game (a long absence, a lost role), weigh an add or a drop from "
        "`pickups` and `drops`, with your playbook's checks, or hold and say why.\n"
        "- To keep an automation from undoing your call, steer it: a pin, or an override at zero for the days "
        "he is out, ending when he is due back.\n"
        "- Log one decision for each player named: a change citing its proposal, or a hold and why.\n"
        "- remember what the follow-up should check, with a recheck day."
    ),
}


# What a check-in reads is most of what it costs: every result is written to the prompt cache and read back at
# each later step. On Opus 5.6 a check-in made thirty lookups, nearly all of them the same ones every time
# (forty stored check-ins, 2026-12-23), so the server makes those first (services/dime/checkin_board.py)
_READING = (
    "The board (get_checkin_board) was read for you just now, right after this message: decide from it, and don't "
    "read again what it holds. `unread` names any part that couldn't be read and what to call for it; if all of "
    "it failed, start from recall, get_automations, get_lineup, get_matchup and weigh_pickups. Most check-ins "
    "need no lookup, or one: look further only when what you find could change a call you are weighing. "
    "get_players has the card of anyone without one, weigh_pickups any other pickup or drop. Make independent "
    "calls together in one response: the lookups, then the proposals, then every log_decision with your notes."
)


def board_call(kind: str, team_id: int, nba_date: date, taken: Sequence[Any] = (), *,
               follow_up: bool = False) -> tuple[str, dict[str, Any]]:
    """The lookup every check-in but an ask's opens with: its team's board, looking back where its kind does
    (or to the day before, for a night follow-up that was skipped: `follow_up`), with a card for each player its
    events (`taken`) name."""
    from services.dime import checkin_board
    ask: dict[str, Any] = {"team_id": team_id}
    if kind == NIGHT:
        ask |= {"night": nba_date.isoformat(), "calls_since": nba_date.isoformat()}
    elif kind == WEEKLY:
        ask |= {"night": (nba_date - timedelta(days=1)).isoformat(),
                "calls_since": (nba_date - timedelta(days=7)).isoformat()}
    elif follow_up:
        ask |= dict.fromkeys(("night", "calls_since"), (nba_date - timedelta(days=1)).isoformat())
    named = list(dict.fromkeys(e.player_id for e in taken))[:checkin_board.CARDS]
    if named:
        ask["players"] = named
    return checkin_board.NAME, ask


def acting_rules(rows: list[str], *, event: bool = False) -> str:
    """The rules of a check-in on a team where Dime acts on some automations (the plan's step 5). An
    event check-in's moves all count under late scratches (autonomy.rows_of), so its rules say that."""
    what = ("Late scratches are at AI on this team and this is their check-in: every move you make in it counts "
            "under them, whatever it changes (slots, adds and drops, lanes). "
            if event else
            f"What you do yourself on this team: {autonomy.words(rows)}. Those automations are at AI; on the "
            "others you review, as in shadow. ")
    return what + (
        "Every proposal you make in a check-in is first logged as what you would do; "
        "log_decision with call change and its proposal_id is what commits it: on an automation at AI it is sent "
        "now through the user's own write routes if the policy allows (get_automations' autopilot section has "
        "the caps, what you have used and what you did lately); anywhere else it stays a review, never sent. A "
        "move the policy blocks or ESPN refuses is left as a chip for the user; don't try it again in this "
        "check-in. So propose freely, but log as a change only what you'd do, and never say a move was made "
        "unless log_decision's action says sent. log_decision records each call you make, holds included. The "
        "user isn't here while you work: they read this conversation later and mark each call agree or disagree."
    )


def brief(kind: str, nba_date: date, team_id: int, *, manual: bool,
          acting: Optional[list[str]] = None, events: Sequence[str] = (), passed_over: Sequence[str] = (),
          questions: Sequence[str] = (), follow_up: bool = False) -> str:
    """The check-in's opening message: what it is, its rules (shadow, or which automations Dime acts
    on), what came in since the last check-in (`events`, one line each, and what check-ins that were skipped
    heard: `passed_over`), what on the board made it run (`questions`), the steps for its kind (a night
    follow-up's first, when that was skipped: `follow_up`), and how far to read. Acting on none and no
    events, it is step 3's brief but for that last part."""
    who = ("The user asked for it from the AI desk." if manual
           else "It started because news came in about the roster." if kind == EVENT
           else "It started on its schedule.")
    # What an event check-in commits counts under late scratches alone (autonomy.rows_of), and a
    # scheduled one's under each move's own row: late scratches act only in event check-ins
    if kind == EVENT:
        acting = [autonomy.LATE_SCRATCH] if autonomy.LATE_SCRATCH in (acting or []) else []
    else:
        acting = [r for r in acting or [] if r != autonomy.LATE_SCRATCH]
    live = bool(acting)
    rules = acting_rules(acting, event=kind == EVENT) if live else _SHADOW
    head = (f"[{LABELS[kind]} for team_id {team_id}, about {nba_date.strftime('%A')} {nba_date.isoformat()}. "
            f"{who} {rules}]")
    close = ("End with a short note for the user: what you sent, what you left for them to send, and what you'd "
             "keep, and why, in a few lines. Your decisions show as their own blocks, so don't list them again."
             if live else
             "End with a short note for the user: what you'd change and what you'd keep, and why, in a few "
             "lines. Your decisions show as their own blocks, so don't list them again.")
    news = ""
    if events:
        lead = ("What came in:" if kind == EVENT else
                "What came in since your last check-in (weigh it in your calls, and log a call on any that "
                "changes one):")
        news = lead + "\n" + "\n".join(events) + "\n\n"
    if passed_over:
        news += ("Also in since your last check-in, when it raised nothing new to decide, so you weren't asked:\n"
                 + "\n".join(passed_over) + "\n\n")
    if questions:
        news += ("What a rule-based look at the board found that you haven't weighed since your last morning check-in, "
                 "which is why this one runs. They are questions, not advice, and it misses things: judge them against "
                 "the rest of the board.\n" + "\n".join(questions) + "\n\n")
    if follow_up:
        day = nba_date - timedelta(days=1)
        news += (f"The night follow-up about {day.strftime('%A')} {day.isoformat()} was left for you, so start with "
                 f"it. {_STEPS[NIGHT]}\n\n")
    return f"{head}\n\n{news}{_STEPS[kind]}\n\n{_READING}\n\n{close}"


def ask_brief(team_id: int, what: str, due_at: datetime, asked_at: datetime, acting: Optional[list[str]], *,
              move: Optional[str] = None, call: str = "", approved: bool = False, automatic: bool = False) -> str:
    """The opening message of a check-in that runs the user's ask (services/dime/asks.py): their words, and
    the rules of a turn whose proposals are live chips. Late scratches act only in event check-ins, so
    they are left out of what Dime does itself here. `move`: the one move the ask comes down to, in words, with
    the `call` that proposes it, whether the user let Dime send it (`approved`) and whether an automation at AI
    does (`automatic`; services/dime/ask_moves.py)."""
    from services.dime.asks import et_words
    rows = [r for r in acting or [] if r != autonomy.LATE_SCRATCH]
    if rows:
        rules = (f"What you do yourself on this team: {autonomy.words(rows)}. Those automations are at AI: "
                 "log_decision with call change and its proposal_id sends the move now through the user's own "
                 "write routes if the policy allows (get_automations' autopilot section has the caps and what "
                 "you have used). Anything else you propose is a chip the user sends themselves from this "
                 "conversation. ")
    else:
        rules = ("No automation is at AI on this team, so you send nothing yourself" + (
                 " but the move they approved, below: anything else" if approved else ": what") +
                 " you propose is a chip the user sends from this conversation. ")
    rules += ("log_decision records each call you make, holds included, a change citing its chip. A move the policy "
              "blocks or ESPN refuses is left as a chip for the user; don't try it again here. Never say a move was "
              "made unless log_decision's action says sent. The user isn't here while you work: they read this "
              "conversation later.")
    head = (f"[The user's ask for team_id {team_id}, due {et_words(due_at)} ET; they asked you for it in a chat on "
            f"{et_words(asked_at)} ET. {rules}]")
    change = ("- If it calls for a change, propose it (propose_lineup, propose_move, or steer, set_lane or cancel_pickup) "
              "and log it as a change citing the chip; run your playbook's checks before an add or a drop. If nothing "
              "should change, log a hold and say why.\n")
    if move is not None and approved:
        change = (f"- The user named the move and approved it: {move}. You send it yourself, and the move is settled: "
                  "don't weigh it again, and put no other in its place. All you decide is whether what they asked holds "
                  f"now, taken at its word. If it does, call {call}, and log it as a change citing the chip: that sends "
                  "it. If it doesn't hold, or you can't tell, log a hold and say what you found.\n")
    elif move is not None:
        waits = "" if automatic else ", which waits for them: they haven't let you send it"
        change = (f"- The user named the move: {move}. If what they asked holds now, taken at its word, call {call}, and "
                  f"log it as a change citing the chip{waits}. If it doesn't hold, or you can't tell, log a hold and "
                  "say what you found.\n")
    return (
        f"{head}\n\nWhat they asked:\n\"{what}\"\n\n"
        "Do it now:\n"
        "- recall your notes on the team, then read what the ask needs (get_lineup, get_players, "
        "get_automations, get_matchup, ...; get_checkin_board is all of the team in one read).\n"
        f"{change}"
        "- If it can't be done as asked (the player's game has locked, the player is no longer on the team), say "
        "so, and do the nearest thing that helps or nothing.\n\n"
        "End with a short note for the user: what you did, what you left for them to send, and why, in a few "
        "lines. Your decisions show as their own blocks, so don't list them again."
    )


def again_brief(calls: Sequence[str]) -> str:
    """What the opening message of a check-in that was cut off adds when it is run again: what the first
    run had decided (`_calls_so_far`), so that nothing is sent twice."""
    lead = ("[You began this check-in before, and a restart of the app cut it off. What you read now is as the team "
            "stands since. ")
    if not calls:
        return lead + "You had logged no decision yet, so do all of it.]"
    return (lead + "These decisions are logged already, and stand:\n" + "\n".join(calls) + "\n"
            "Don't log or send any of them again. ESPN's roster can be a while behind an add or a drop: one that was sent, "
            "or counts as made, isn't made again when the roster doesn't show it, nor another in its place. A change with "
            "no record that it was sent: if the team shows it wasn't made and it is still right, make it now. Then do what "
            "is left of the check-in, and let your note at the end cover all of it.]")


# ------------------------------- running one ------------------------------- #

# Every check-in's first call sends the same fixed prefix (Dime's instructions and the check-in
# tools, about 20k tokens), which the prompt cache keeps 5 minutes from its last read. A call can
# read it only once the call that wrote it has begun to answer, so check-ins started together
# (every team's slot comes due at the same time) would each write it: $5 a million tokens where a
# read is $0.20. The first check-in after a quiet spell leads and starts at once; one that starts
# soon after waits until the stagger past the leader's start, when the prefix is cached. The
# leader is every worker process's (core/shared_state.py), else this process's (`_stagger`).
_QUIET_S = 240.0  # this long after the leader's start, the prefix may be gone (the cache keeps 300)
_leader_at = float("-inf")  # when the current leader started (monotonic seconds)
_LEADER = "checkin-prefix-leader"


def _stagger(now: float) -> float:
    """How long a check-in starting at `now` (monotonic seconds) waits before its first call."""
    global _leader_at
    stagger = settings.autopilot_checkin_stagger_seconds
    if stagger <= 0:
        return 0.0
    if now - _leader_at > _QUIET_S:
        _leader_at = now
        return 0.0
    return max(_leader_at + stagger - now, 0.0)


async def _prefix_wait() -> float:
    """`_stagger` with the leader every worker process shares, when Redis can be asked."""
    stagger = settings.autopilot_checkin_stagger_seconds
    if stagger > 0 and shared_state.configured():
        now = wall_clock()
        try:
            leader_at, leading = await shared_state.first_since(_LEADER, now, _QUIET_S)
            return 0.0 if leading else max(leader_at + stagger - now, 0.0)
        except shared_state.SharedStateUnavailable:
            pass
    return _stagger(monotonic())


def reset_stagger() -> None:
    """Forget the leader (tests)."""
    global _leader_at
    _leader_at = float("-inf")


@dataclass(frozen=True)
class Started:
    checkin_id: int
    team_id: int
    kind: str
    nba_date: date


async def _start(team_id: int, user_id: int, kind: str, nba_date: date, due_at: datetime, *, manual: bool,
                 now: datetime, ask: Optional[AiAsk] = None) -> Optional[int]:
    """Claim the check-in, reserve its spend, open its conversation and hand it to its flow, which runs it
    (`run`). Returns its id, or None when another look has it. A scheduled one the budget refuses is claimed
    as `skipped`; a manual one raises instead. With `ask`, it runs the user's ask (kind ask): it takes the ask
    (None when a cancel or another start got there first), takes no events, and its proposals are live."""
    reservation_id = await spend.reserve_autopilot(user_id)
    if reservation_id is None:
        if manual:
            raise ServiceUnavailableError("AI_AUTOPILOT_BUDGET_REACHED",
                                          "Dime's check-ins have used this month's budget; it resets on the 1st",
                                          log_level="warning")
        await _claim(team_id, user_id, kind, nba_date, due_at, manual=False, now=now, state=SKIPPED, reason="budget")
        return None
    checkin_id = await _claim(team_id, user_id, kind, nba_date, due_at, manual=manual, now=now)
    if checkin_id is None:
        await spend.cancel(reservation_id)
        return None
    if ask is not None:
        from services.dime import asks
        try:
            took = await asks.take(ask.id, checkin_id, now)
        except Exception:
            await spend.cancel(reservation_id)
            await _drop(checkin_id)
            raise
        if not took:
            await spend.cancel(reservation_id)
            await _drop(checkin_id)
            await _look_again(team_id, checkin_id)
            return None
    from services.dime import events
    autopilot: Optional[Autopilot] = None
    taken: list[Any] = []
    try:
        autopilot = await _autopilot_row(team_id)
        if ask is None:
            # An ask is the user's errand: events wait for the next check-in (or their own, once it ends)
            taken = await events.take(team_id, checkin_id, now, row=autopilot)
    except Exception:
        get_logger().exception("ai_checkin_events_failed", checkin_id=checkin_id, team_id=team_id)
        taken = []
    if kind == EVENT and not taken:
        # Another check-in took them between the kick and this claim
        await spend.cancel(reservation_id)
        await _settle(checkin_id, SKIPPED, "no_events", None, 0, now)
        await _freed(team_id, checkin_id)
        return None
    try:
        if manual or kind not in QUIETABLE:     # one that may be skipped gets its own with its turn (`_turn_of`)
            await _open_conversation(checkin_id, user_id, team_id, _title(kind, nba_date, ask))
    except Exception:
        get_logger().exception("ai_checkin_start_failed", checkin_id=checkin_id, team_id=team_id, kind=kind)
        await spend.cancel(reservation_id)
        if taken:
            await _release_events(checkin_id)
        await _settle(checkin_id, FAILED, "start_failed", None, 0, _now())
        if ask is None:      # an ask's own start fails inside its team's look at the asks, which goes on
            await _freed(team_id, checkin_id)
        if manual:           # and a scheduled one's inside the look at the team, which times the next
            await _look_again(team_id, checkin_id)
            raise
        return checkin_id
    from services.steps import checkin_flow
    await checkin_flow.hand_over(checkin_id, reservation_id)
    return checkin_id


def _hold() -> timedelta:
    """How long a run keeps its conversation: the turn's own deadline, plus its wait for the cached prefix
    (`_stagger`), plus a margin."""
    return timedelta(seconds=settings.autopilot_checkin_timeout_seconds + settings.autopilot_checkin_stagger_seconds
                     + 30)


def _title(kind: str, nba_date: date, ask: Optional[AiAsk]) -> str:
    return title_of(kind, nba_date) if ask is None else conversations.title_of(f"You asked: {ask.what}")


async def _open_conversation(checkin_id: int, user_id: int, team_id: int, title: str) -> int:
    """The check-in's conversation, which the desk can open from now on."""
    conversation = await conversations.create(user_id, team_id, kind=conversations.CHECKIN, title=title)
    await conversations.claim(conversation.id, user_id, _hold())
    await _attach(checkin_id, conversation.id)
    return conversation.id


# The automations whose moves drop a player: where Dime acts on one, the team's first draft picks
# are protected once (services/moves/roster_protection.py `seed`), before the check-in's header lists them
DROPPING_ROWS = frozenset({autonomy.DAILY_ACTIONS, autonomy.LANES, autonomy.LATE_SCRATCH})


async def _seed_protections(team_id: int, user_id: int, autopilot: Optional[Autopilot]) -> None:
    """The cutover from Dime's top-six rule to the user's protections, once per team Dime drops
    players on. A failure is logged and tried again at the next check-in; the check-in goes on."""
    if autopilot is None or getattr(autopilot, "protections_seeded_at", None) is not None:
        return
    if not DROPPING_ROWS & set(autonomy.acting_rows(autopilot)):
        return
    from services.moves import roster_protection
    try:
        await roster_protection.seed_for(team_id, user_id)
    except Exception as exc:
        get_logger().warning("roster_protection_seed_failed", team_id=team_id, error=str(exc))


async def run(checkin_id: int, reservation_id: Optional[int] = None, *, retried: bool = True) -> CheckinAnswer:
    """Run a claimed check-in to its end: the step of its flow (services/steps/checkin_flow.py).

    One run at a time, on any worker and any container: a call for a check-in that is still running waits
    for its end, and finds it over. When the process that ran it died, Postgres lets go of its lock, and
    this run is the second (`_RUNS` at most, and a scheduled one only while its window is open): it is told
    what the first had decided, and pays for its own answer. `reservation_id` is the budget its start put by
    for the first. `retried`: whether whoever calls asks again when this run is cut off too."""
    wait = (_SCREEN_FOR + _hold()).total_seconds()
    async with locks.held(locks.CHECKIN, checkin_id, wait_seconds=wait):
        row = await _begin(checkin_id, _now())
        if row is None:
            ended = await _get(checkin_id)
            if reservation_id is not None and ended is not None and ended.runs == 0:
                await spend.cancel(reservation_id)      # given up on before any run of it began: nothing was spent
            return CheckinAnswer(outcome="over")
        if row.runs > 1:
            get_logger().warning("ai_checkin_again", checkin_id=checkin_id, team_id=row.team_id_id, kind=row.kind,
                                 runs=row.runs)
        return await _go(row, reservation_id, retried=retried and row.runs < _RUNS)


async def _go(row: AiCheckin, reservation_id: Optional[int], *, retried: bool) -> CheckinAnswer:
    """`run`, once the check-in is this process's: its turn, or why there is none."""
    from services.dime import acting, asks
    checkin_id, team_id, user_id, kind, nba_date = row.id, row.team_id_id, row.user_id_id, row.kind, row.nba_date
    turn: Optional[agent.Turn] = None
    found = Screened()
    state, reason = FAILED, "start_failed"
    worn_out = row.runs > _RUNS
    if row.runs > 1:
        reservation_id = None       # the first run's: what it had spent when it died is charged at the ceiling
    try:
        if row.runs > 1:
            await acting.settle_cut_off(row)
        ask = (await asks._of_checkins([checkin_id])).get(checkin_id) if kind == ASK else None
        taken = await _events_of(checkin_id) if kind != ASK else []
        if worn_out or (row.runs > 1 and not await _still_open(row, _now())) or (kind == ASK and ask is None):
            reason = "cut_off"      # an ask it never took is still waiting, and gets a check-in of its own
        elif kind == EVENT and not taken:
            state, reason = SKIPPED, "no_events"
        else:
            if reservation_id is None:
                reservation_id = await spend.reserve_autopilot(user_id)
            if reservation_id is None:
                reason = "budget"
            else:
                if kind in QUIETABLE and not row.manual and row.runs == 1:
                    found = await _screen(row, taken)
                if found.new == []:
                    state, reason = SKIPPED, QUIET
                else:
                    turn, header_line = await _turn_of(row, reservation_id, ask, taken, found)
    except asyncio.CancelledError:
        if turn is None and reservation_id is not None:     # nothing was asked, and a next run puts its own by
            await spend.cancel(reservation_id)
        raise
    except Exception:
        get_logger().exception("ai_checkin_start_failed", checkin_id=checkin_id, team_id=team_id, kind=kind)
    if turn is not None:
        state = await _run(turn, header_line, checkin_id, team_id, kind, retried=retried)
        return CheckinAnswer(outcome="done" if state == DONE else "failed")
    if reservation_id is not None:
        await spend.cancel(reservation_id)
    # What it died on twice isn't given to another check-in, which would begin from nothing; and news that raised
    # no question is answered: given back, it would start the next event check-in at once
    if not worn_out and reason != QUIET:
        await _release_events(checkin_id)
    if row.conversation_id_id is not None:
        await conversations.release(row.conversation_id_id, unless_pending=True)
    await _settle(checkin_id, state, reason, None, 0, _now(), run=row.runs)
    await _freed(team_id, checkin_id)
    await _look_again(team_id, checkin_id)
    return CheckinAnswer(outcome="skipped" if state == SKIPPED else "failed")


@dataclass(frozen=True)
class Screened:
    """What the look before a check-in found: the questions on its board that are new since Claude last looked
    (None: it can't say, so the check-in runs), and the board it read."""

    new: Optional[list[Any]] = None
    board: Optional[ToolOutcome] = None


async def _screen(row: AiCheckin, taken: Sequence[Any]) -> Screened:
    """Whether a check-in between two mornings has anything to decide. Whatever goes wrong here, it runs."""
    from services.dime import checkin_board, checkin_graph_runs, events
    checkin_id, team_id, now = row.id, row.team_id_id, _now()
    board: Optional[ToolOutcome] = None
    try:
        async with asyncio.timeout(_SCREEN_FOR.total_seconds()):
            seen = await checkin_graph_runs.looked_at(team_id, now)
            if seen is None:
                return Screened()
            news = {e.player_id for e in taken}
            if len(news) > checkin_board.CARDS:         # those past it get no card, so nobody weighs their news
                get_logger().info("ai_checkin_look", checkin_id=checkin_id, quiet=None, why="much_news")
                return Screened()
            # A check-in that was skipped kept its news, which can still make a question Claude had a new one
            news |= {e.player_id for e in await events.passed_over(team_id, checkin_id)}
            name, ask = board_call(row.kind, team_id, row.nba_date, taken)
            read = await run_tool(name, ask, ctx=ToolContext(user_id=row.user_id_id, checkin_id=checkin_id,
                                                             checkin_run=row.runs))
            if read.is_error:
                return Screened()           # its turn reads it again, and is told what to do without it
            board = read
            data = in_eastern(json.loads(read.content))
            on_it = Board(data, now, ask.get("players") or [])
            return Screened(await checkin_graph_runs.before(checkin_id, on_it, seen, news), board)
    except Exception:
        get_logger().exception("ai_checkin_look_failed", checkin_id=checkin_id, team_id=team_id)
        return Screened(board=board)


async def _still_open(row: AiCheckin, now: datetime) -> bool:
    """Whether a scheduled check-in's window is open. One that has none (the user started it, or news did)
    is good until it is failed as stale."""
    if row.manual or row.kind == EVENT:
        return True
    slots = (await calendar(now)).slots()
    return any(s.kind == row.kind and s.nba_date == row.nba_date and now < s.closes_at for s in slots)


@db_operation("ai.checkin_follow_up_owed")
def _follow_up_owed(team_id: int, nba_date: date) -> bool:
    """Whether the night follow-up about the day before was skipped, so that day's calls are the morning's to judge."""
    return (AiCheckin.select()
            .where(AiCheckin.team_id == team_id, AiCheckin.kind == NIGHT, AiCheckin.state == SKIPPED,
                   AiCheckin.reason == QUIET, AiCheckin.nba_date == nba_date - timedelta(days=1)).exists())


async def _turn_of(row: AiCheckin, reservation_id: int, ask: Optional[AiAsk], taken: Sequence[Any],
                   found: Screened) -> tuple[agent.Turn, str]:
    """The check-in's turn and its header, from what is stored: any process can run it, and run it again.
    `found` is what the look before its first run did."""
    from services.dime import events
    checkin_id, team_id, user_id, kind, nba_date = row.id, row.team_id_id, row.user_id_id, row.kind, row.nba_date
    autopilot = await _autopilot_row(team_id)
    await _seed_protections(team_id, user_id, autopilot)
    conversation_id = row.conversation_id_id
    if conversation_id is None or not await conversations.keep(conversation_id, _hold()):
        # The user deleted it, or is in the middle of a turn in it: one conversation runs one turn at a time
        conversation_id = await _open_conversation(checkin_id, user_id, team_id, _title(kind, nba_date, ask))
        row.conversation_id_id = conversation_id
    header_line = await agent.header(user_id, team_id, conversation_id=conversation_id)
    acting = autonomy.acting_rows(autopilot)
    follow_up = kind == MORNING and await _follow_up_owed(team_id, nba_date)
    if ask is None:
        message = brief(kind, nba_date, team_id, manual=row.manual, acting=acting, events=events.brief_lines(taken),
                        passed_over=events.brief_lines(await events.passed_over(team_id, checkin_id)),
                        questions=[f"- {fork.asks} ({fork.why})" if fork.why else f"- {fork.asks}"
                                   for fork in found.new or ()], follow_up=follow_up)
    else:
        from services.dime import ask_moves
        named = {"move": ask_moves.summary(ask.move), "call": ask_moves.call(ask.move, nba_date),
                 "approved": ask.approved_at is not None,
                 "automatic": ask_moves.automatic(ask.move, autopilot)} if ask.move else {}
        message = ask_brief(team_id, ask.what, _aware(ask.due_at), _aware(ask.created_at), acting, **named)
    if row.runs > 1:
        message = f"{message}\n\n{again_brief(await _calls_so_far(checkin_id))}"
    return agent.Turn(conversation_id=conversation_id, user_id=user_id, message=message,
                      history=conversations.History(), reservation_id=reservation_id,
                      tools=agent.CHECKIN_TOOLS if ask is not None else agent.CHECKIN_RUN_TOOLS,
                      allowed=agent.CHECKIN_ALLOWED if ask is not None else agent.CHECKIN_RUN_ALLOWED,
                      # An ask is the user's errand and may need none of the board
                      opening=() if ask is not None else (board_call(kind, team_id, nba_date, taken,
                                                                     follow_up=follow_up),),
                      opened={} if found.board is None else {CHECKIN_BOARD_NAME: found.board},
                      checkin_id=checkin_id, checkin_run=row.runs,
                      live_chips=ask is not None, limits=agent.Limits.checkin()), header_line


async def _run(turn: agent.Turn, header_line: str, checkin_id: int, team_id: int, kind: str, *,
               retried: bool = False) -> str:
    """The check-in's turn (after its wait for the cached prefix, `_stagger`), then its row settled
    with the turn's outcome and cost, then the team kicked for any event that came in while it ran.
    Returns the state it ended in. Cancelled (we are stopping) with somebody who asks again (`retried`),
    it stays running, for the run that comes next."""
    result: Optional[agent.TurnResult] = None
    state = RUNNING
    began = left = False
    wait = 0.0  # `_end` logs it even when the wait itself was cancelled
    try:
        wait = await _prefix_wait()
        if wait > 0:
            await asyncio.sleep(wait)  # noqa: TID251 for the check-in ahead to fill the prompt's cache
        began = True
        result = await agent.run_turn(turn, agent.Emitter(), header_line=header_line)
    except asyncio.CancelledError:
        left = retried
        raise
    finally:
        if left:
            if not began and turn.reservation_id is not None:       # the next run puts its own by
                await spend.cancel(turn.reservation_id)
            get_logger().warning("ai_checkin_cut_off", checkin_id=checkin_id, team_id=team_id, kind=kind)
        else:
            state = await _end(turn, result, checkin_id, team_id, kind, began=began, wait=wait)
    if state == DONE:
        await _graph(team_id)
    return state


async def _end(turn: agent.Turn, result: Optional[agent.TurnResult], checkin_id: int, team_id: int, kind: str, *,
               began: bool, wait: float) -> str:
    """The check-in's row settled with what its turn came to (no `result`: it was cancelled), and whatever
    waited for the team told."""
    if not began:
        # Cancelled in its wait (a shutdown): no call went out, and the turn that would settle the
        # reservation and free the conversation never ran
        await _hand_back(turn, checkin_id)
    elif result is None and not turn.asked:
        # Cancelled in its opening lookups: the turn settled its own, but its events reached no one
        await _release_events(checkin_id)
    ok = result is not None and result.outcome == "ok"
    state, reason = ((DONE, None) if ok else
                     (FAILED, result.outcome if result is not None else "crashed" if turn.asked else "start_failed"))
    cost = result.cost if result is not None else turn.cost
    try:
        await _settle(checkin_id, state, reason, result.turn_id if result is not None else None, cost, _now(),
                      run=turn.checkin_run)
    except Exception:
        get_logger().exception("ai_checkin_settle_failed", checkin_id=checkin_id)
    get_logger().info("ai_checkin", checkin_id=checkin_id, team_id=team_id, kind=kind, state=state,
                      reason=reason, cost_micros=cost, decisions=turn.decisions, proposals=len(turn.proposals),
                      waited_s=round(wait, 1))
    await _freed(team_id, checkin_id)
    await _after(team_id, turn.user_id)
    await _look_again(team_id, checkin_id)
    return state


async def _graph(team_id: int) -> None:
    """What the decision graph makes of the check-in, recorded beside it: nothing waits on it or acts on it."""
    from services.dime import checkin_graph_runs
    try:
        await checkin_graph_runs.beside(team_id, _now())
    except Exception:
        get_logger().exception("ai_checkin_graph_failed", team_id=team_id)


async def _hand_back(turn: agent.Turn, checkin_id: int) -> None:
    """What a check-in that never made its first call took at its start, as a failed start gives it
    back: its spend reservation (nothing was spent), its events (for the next check-in) and its
    conversation."""
    try:
        if turn.reservation_id is not None:
            await spend.cancel(turn.reservation_id)
    except Exception:
        get_logger().exception("ai_checkin_reservation_cancel_failed", checkin_id=checkin_id)
    await _release_events(checkin_id)
    try:
        await conversations.release(turn.conversation_id)
    except Exception:
        get_logger().exception("ai_checkin_conversation_release_failed", checkin_id=checkin_id)


async def _release_events(checkin_id: int) -> None:
    """The events a check-in took, given to the next one."""
    from services.dime import events
    try:
        await events.release(checkin_id)
    except Exception:
        get_logger().exception("ai_checkin_events_release_failed", checkin_id=checkin_id)


async def _freed(team_id: int, checkin_id: int) -> None:
    """The asks that fell due while the team's check-in ran can go."""
    from services.steps import ask_flow
    await ask_flow.freed(team_id, checkin_id)


async def _look_again(team_id: int, checkin_id: int) -> None:
    """The team's Team object looks at it now: it held the time the check-in would have been given up on."""
    from services.steps import team_flow
    await team_flow.freed(team_id, checkin_id)


async def _after(team_id: int, user_id: int) -> None:
    """Once a check-in is settled: what it did may have changed the roster, and events that came in
    while it ran wait for a kick."""
    from services.dime import events
    if not events.enabled():
        return
    # A move it made (or one the user sent from its chips meanwhile) may have changed the roster
    events.forget_roster(team_id)
    try:
        await events.kick(team_id, user_id, _now())
    except Exception:
        get_logger().exception("ai_checkin_event_kick_failed", team_id=team_id)


async def start_slot(row: Autopilot, slot: Slot, now: datetime) -> Optional[Started]:
    """Start a scheduled check-in that is due (an event kick found it so): it takes the team's
    pending events. Within the day's cap, like a look (desk runs don't count)."""
    team_id, user_id = row.team_id_id, row.user_id_id
    if await _ran_since(team_id, now - timedelta(days=1), scheduled_only=True) >= settings.autopilot_checkins_per_day:
        return None
    checkin_id = await _start(team_id, user_id, slot.kind, slot.nba_date, slot.due_at, manual=False, now=now)
    return None if checkin_id is None else Started(checkin_id, team_id, slot.kind, slot.nba_date)


async def start_ask(ask: AiAsk, now: datetime) -> Optional[int]:
    """Start the check-in that runs the user's due ask (services/dime/asks.py), about the fantasy day it runs
    on: its id, or None when the team has a check-in running (the ask waits) or the ask was taken first.
    A budget that refuses it raises (AI_AUTOPILOT_BUDGET_REACHED)."""
    return await _start(ask.team_id_id, ask.user_id_id, ASK, fantasy_day(now), _aware(ask.due_at), manual=True,
                        now=now, ask=ask)


async def start_event(row: Autopilot, today: date, now: datetime) -> Optional[Started]:
    """Start an event check-in about `today` for the team's pending events (events.kick checked the caps)."""
    team_id, user_id = row.team_id_id, row.user_id_id
    checkin_id = await _start(team_id, user_id, EVENT, today, now, manual=False, now=now)
    return None if checkin_id is None else Started(checkin_id, team_id, EVENT, today)


async def _run_slots(row: Autopilot, slots: list[Slot], now: datetime, out: dict[str, Any]) -> None:
    """The team's check-ins at a look: the first due one started, closed windows recorded as missed, and,
    with nothing running, the team's waiting events given their turn (events.kick)."""
    team_id, user_id = row.team_id_id, row.user_id_id
    taken = await _taken(team_id, sorted({s.nba_date for s in slots}))
    busy = await _busy(team_id)
    # The day's cap counts scheduled check-ins only: runs from the desk never use up a slot
    ran = await _ran_since(team_id, now - timedelta(days=1), scheduled_only=True)
    for slot in slots:
        if (slot.kind, slot.nba_date) in taken:
            continue
        state = standing(slot, now, row.active_since)
        if state == "missed":
            if await _claim(team_id, user_id, slot.kind, slot.nba_date, slot.due_at, manual=False, now=now,
                            state=MISSED, reason="window_closed") is not None:
                out["missed"] += 1
        elif state == "due" and not busy:
            if ran >= settings.autopilot_checkins_per_day:
                if await _claim(team_id, user_id, slot.kind, slot.nba_date, slot.due_at, manual=False, now=now,
                                state=SKIPPED, reason="daily_cap") is not None:
                    out["skipped"] += 1
                continue
            checkin_id = await _start(team_id, user_id, slot.kind, slot.nba_date, slot.due_at, manual=False,
                                      now=now)
            if checkin_id is None:
                out["skipped"] += 1
                continue
            busy, ran = True, ran + 1
            out["started"].append(Started(checkin_id, team_id, slot.kind, slot.nba_date))
    if not busy:
        # Events that waited (a check-in was running, one was about to open): their turn now
        started = await _kick_events(row, now)
        if started is not None:
            out["started"].append(started)


def next_look(upcoming: Sequence[Slot], taken: set[tuple[str, date]], active_since: datetime, now: datetime,
              running: Optional[AiCheckin], *, off: bool = False) -> tuple[Optional[datetime], bool]:
    """When the team's schedule is next looked at, and whether that look waits on the check-in running
    on it. The first scheduled check-in it hasn't had whose window is still open (and closes after the
    team was switched on) decides: before it opens, its opening; open already (the team was busy, or its
    start failed), the running check-in's stale time (its end looks sooner, `_look_again`), or with none
    running a minute on. Off (the server's switch), open ones are passed over: only openings are looked at.
    None when nothing opens in the look-ahead."""
    for slot in upcoming:
        if (slot.kind, slot.nba_date) in taken or slot.closes_at <= now or slot.closes_at <= active_since:
            continue
        if slot.due_at > now:
            return slot.due_at, False
        if off:
            continue
        if running is not None and running.stale_at is not None:
            return _aware(running.stale_at), True
        return now + _RETRY, False
    return None, False


@db_operation("ai.autopilot_next")
def _set_next(team_id: int, at: Optional[datetime], waits_on: Optional[int] = None) -> None:
    """Write the team's next look, which the Team object's timer is set for. One that waits on a running
    check-in is now instead when that one finished before this write, so its end can't slip past."""
    if waits_on is None:
        Autopilot.update(next_checkin_at=at).where(Autopilot.team_id == team_id).execute()
        return
    db.execute_sql(
        "UPDATE usr.autopilot SET next_checkin_at = CASE WHEN EXISTS (SELECT 1 FROM usr.ai_checkins "
        "WHERE id = %s AND state = 'running') THEN %s ELSE now() END WHERE team_id = %s",
        (waits_on, at, team_id))


@db_operation("ai.autopilot_clear_next")
def _clear_next(team_id: int, *, barred: bool) -> None:
    """Drop the next look of a team that isn't run any more: paused, no longer its owner's, or (`barred`)
    without CV AI access. Checked again in the write, so a resume that lands after this look read the team
    (its own look written as now) stands."""
    db.execute_sql(
        "UPDATE usr.autopilot a SET next_checkin_at = NULL WHERE a.team_id = %s AND (%s OR a.paused_at IS NOT NULL "
        "OR NOT EXISTS (SELECT 1 FROM usr.teams t WHERE t.team_id = a.team_id AND t.user_id = a.user_id))",
        (team_id, barred))


async def _look(row: Autopilot, cal: Calendar, now: datetime, *, off: bool) -> None:
    """Write the team's next look."""
    team_id, upcoming = row.team_id_id, cal.upcoming(now)
    taken = await _taken(team_id, sorted({s.nba_date for s in upcoming}))
    running = await running_on(team_id)
    at, waits = next_look(upcoming, taken, _aware(row.active_since), now, running, off=off)
    if at is None:
        at = await _past_the_look_ahead(cal.today)
    await _set_next(team_id, at, running.id if waits and running is not None else None)


async def _past_the_look_ahead(today: date) -> Optional[datetime]:
    """When a team with nothing in the look-ahead is looked at again: the day before the schedule's next
    game day (its 3 AM ET); None when the schedule holds no later game (a change to it has every team
    looked at)."""
    day = await _next_game_day(today + timedelta(days=LOOK_DAYS))
    return et_at(day - timedelta(days=1), time(3)) if day is not None else None


async def run_due(team_id: int, now: Optional[datetime] = None) -> dict[str, Any]:
    """One look at the team's schedule: start the first check-in that is due (one at a time, within the
    day's cap), record the ones whose window closed as missed, and write the team's next look. One that is
    paused, no longer its owner's or without CV AI access gets no next look. With the server's switch off
    nothing starts, and the next look is the next check-in's opening, so the schedule carries on once it is
    back. A next look that can't be written raises: without one the team would not be looked at again."""
    now = now or _now()
    off = not settings.ai_enabled or not settings.autopilot_enabled
    out: dict[str, Any] = {"off": off, "started": [], "missed": 0, "skipped": 0}
    row = await _live(team_id)
    if row is None or not allowed(team_id, row.user_id_id):
        await _clear_next(team_id, barred=row is not None)
        return out
    cal = await calendar(now, LOOK_DAYS)
    if not off:
        # Yesterday's too: a check-in whose window closed while no look ran (the flows down past the
        # 3 AM rollover) is still recorded as missed. Only today's can be due.
        slots = cal.slots(cal.today - timedelta(days=1)) + cal.slots()
        try:
            await _run_slots(row, slots, now, out)
        except Exception:
            # Its next look, a minute on, finds the check-in still due and tries again
            get_logger().exception("ai_checkins_team_failed", team_id=team_id)
    await _look(row, cal, now, off=off)
    from services.dime import events
    if not off and events.watches(row):
        # The roster that says what the team hears (usr.autopilot_rosters) follows ESPN at each look: a move
        # made on ESPN itself, or a team that just started to listen. Last, so a check-in that is due doesn't
        # wait on ESPN, and only past the cached read's time
        await events.refresh_roster(team_id, row.user_id_id)
    get_logger().info("ai_checkins_look", team_id=team_id, started=len(out["started"]), missed=out["missed"],
                      skipped=out["skipped"], off=off)
    return out


async def _kick_events(row: Autopilot, now: datetime) -> Optional[Started]:
    from services.dime import events
    if not events.enabled():
        return None
    try:
        return await events.kick(row.team_id_id, row.user_id_id, now, row=row)
    except Exception:
        get_logger().exception("ai_checkin_event_kick_failed", team_id=row.team_id_id)
        return None


# ------------------------------- the AI desk ------------------------------- #


def _ensure_allowed(team_id: int, user_id: int) -> None:
    if not settings.autopilot_enabled:
        raise ServiceUnavailableError("AI_AUTOPILOT_DISABLED", "Dime's check-ins are turned off", log_level="info")
    if not allowed(team_id, user_id):
        raise AuthorizationError("AI_AUTOPILOT_NOT_ALLOWED", "Dime runs only on the teams of an account with CV AI")


async def _ensure_owned(team_id: int, user_id: int) -> None:
    if not await _owns(team_id, user_id):
        raise NotFoundError("TEAM_NOT_FOUND", "Team not found")


async def run_now(user_id: int, team_id: int, kind: Optional[str] = None,
                  now: Optional[datetime] = None) -> AiCheckin:
    """A check-in the user starts from the AI desk, on or off the schedule (it doesn't take a slot).
    Without `kind`, the clock picks: morning (weekly on a matchup's first day), pre-lock in the hours
    before the first tip, the night follow-up on yesterday after it."""
    now = now or _now()
    await _ensure_owned(team_id, user_id)
    _ensure_allowed(team_id, user_id)
    if kind is not None and kind not in KINDS:
        raise AppError("AI_CHECKIN_INVALID", "A check-in is morning, weekly, pre_lock or night", status_code=422)
    for dead in await sweep_team(team_id, now):     # one whose process died doesn't hold the team
        await _freed(team_id, dead)
        await _look_again(team_id, dead)
    if await _busy(team_id):
        raise ConflictError("AI_CHECKIN_RUNNING", "A check-in is already running on this team; wait for it to finish")
    if await _ran_since(team_id, now - timedelta(days=1)) >= settings.autopilot_checkins_per_day:
        raise AppError("AI_CHECKIN_DAILY_LIMIT", "This team has had today's check-ins; try again tomorrow",
                       status_code=429, api_status=ApiStatus.RATE_LIMITED, log_level="info")
    cal = await calendar(now)
    kind = kind or default_kind(now, cal.today, cal.tips.get(cal.today), cal.matchup_start)
    checkin_id = await _start(team_id, user_id, kind, day_of(kind, cal.today), now, manual=True, now=now)
    if checkin_id is None:  # one started between the check above and the claim
        raise ConflictError("AI_CHECKIN_RUNNING", "A check-in is already running on this team; wait for it to finish")
    row = await _get(checkin_id)
    if row is None:
        raise AppError("AI_CHECKIN_INVALID", "The check-in didn't start; try again", status_code=500)
    return row


async def set_autopilot(user_id: int, team_id: int, change: levels.Change) -> None:
    """The team's automation levels and autopilot switch (services/moves/levels.py). Check-ins on starts
    (or resumes) them, off pauses them; a pause Dime made itself is lifted the same way. Saved through
    services/steps/settings_flow.py, which has the team's timers follow it."""
    from services.steps import settings_flow
    await _ensure_owned(team_id, user_id)
    _ensure_allowed(team_id, user_id)
    checked = levels.check(change)
    await settings_flow.put(user_id, "dime", asdict(checked), team_id)


def next_slot(cal: Calendar, row: Optional[Autopilot], taken: set[tuple[str, date]],
              now: datetime) -> Optional[Slot]:
    """The team's next scheduled check-in: today's first that is still open and not yet run, or
    tomorrow's first."""
    if row is None or row.paused_at is not None:
        return None
    for slot in cal.slots():
        if (slot.kind, slot.nba_date) not in taken and now < slot.closes_at and slot.closes_at > row.active_since:
            return slot
    tomorrow = cal.slots(cal.today + timedelta(days=1))
    return tomorrow[0] if tomorrow else None


async def teams_of(user_id: int, now: Optional[datetime] = None) -> list[dict[str, Any]]:
    """The user's teams Dime may run on (every one, for an account with CV AI access), with each one's
    switch, next check-in and automations table."""
    now = now or _now()
    if user_id not in settings.ai_agent_user_ids:
        return []
    pairs = await _autopilot_teams(user_id)
    if not pairs:
        return []
    cal = await calendar(now)
    days = sorted({s.nba_date for s in cal.slots()})
    prefs, team_prefs = await levels.prefs_of(user_id, [t for t, _ in pairs])
    out = []
    for team_id, row in pairs:
        taken = await _taken(team_id, days) if row is not None else set()
        out.append(team_view(team_id, row, next_slot(cal, row, taken, now), prefs, team_prefs.get(team_id)))
    return out


def team_view(team_id: int, row: Optional[Autopilot], upcoming: Optional[Slot], prefs: Any = None,
              team_pref: Any = None) -> dict[str, Any]:
    """The team's switch, its next check-in and its automations table (`prefs` and `team_pref` are the
    account's notification preferences and the team's override, which hold lineup's, late scratches' and
    daily actions' levels below AI)."""
    on = automation_settings.of(prefs, team_pref)
    return {
        "team_id": team_id,
        "on": row is not None and row.paused_at is None,
        "active_since": row.active_since if row is not None else None,
        "paused_at": row.paused_at if row is not None else None,
        "paused_by": row.paused_by if row is not None else None,
        "paused_reason": row.paused_reason if row is not None else None,
        "next": None if upcoming is None else {"kind": upcoming.kind, "date": upcoming.nba_date,
                                               "due_at": upcoming.due_at},
        "autopilot": autonomy.switch_on(row),
        "rows": autonomy.table(row, lineup_below_ai=levels.lineup_below_ai(on), late_scratch_below_ai=on.late_scratch,
                               daily_actions_below_ai=on.daily_actions),
    }


def summary_of(row: AiCheckin, tally: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    t = tally or {}
    return {
        "checkin_id": row.id,
        "team_id": row.team_id_id,
        "kind": row.kind,
        "date": row.nba_date,
        "manual": row.manual,
        "state": row.state,
        "reason": row.reason,
        "due_at": row.due_at,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "conversation_id": row.conversation_id_id,
        "title": title_of(row.kind, row.nba_date),
        "cost_usd": (row.cost_micros or 0) / 1e6,
        "decisions": t.get("decisions", 0),
        "changes": t.get("changes", 0),
        "agree": t.get("agree", 0),
        "disagree": t.get("disagree", 0),
        "sent": t.get("sent", 0),
        "events": t.get("events", []),
    }


async def inbox(user_id: int, team_id: Optional[int] = None, limit: int = 30) -> list[dict[str, Any]]:
    rows, tallies = await _list(user_id, team_id, limit)
    return [summary_of(r, tallies.get(r.id)) for r in rows]


async def summary(checkin_id: int) -> Optional[dict[str, Any]]:
    row = await _get(checkin_id)
    return None if row is None else summary_of(row, await _tally(checkin_id))


async def of_conversation(conversation_id: int, user_id: int) -> Optional[dict[str, Any]]:
    row = await _of_conversation(conversation_id, user_id)
    return None if row is None else summary_of(row, await _tally(row.id))
