"""
What Court Vision does on a team before a game day's first tip, at the team's own times:

- its daily actions, for a team at Act (services/moves/daily_actions_job.py): from 150 minutes before the tip until it;
- then its lineup alert, or auto-lineup (services/moves/lineup_editor_service.py): from the team's own minutes before the
  tip until 15 before it, and for five minutes at the least. A pickup is on the roster by the time the lineup is filled.

Both are part of the look at the team that the flows service has made when one falls due (services/steps/team_flow.py), and
its owner is told what was done, by email or push, as they picked for that kind of alert.

Each is done for the day once usr.notification_log says so (sent or skipped), so a look made again does nothing twice.
One that couldn't be done (ESPN or the writer didn't answer, or a suggestion that couldn't be sent) is a `failed` row, and
is tried again 15 minutes on, or at the team's next look if that is sooner, while its time lasts. The owner is told of a
lineup that couldn't be set on the last try, or as soon as ESPN refuses it or the league's sign-in, which no later try
would change.

One process at a time does this on a team. What ESPN took is in usr.roster_moves before anybody is told, so a process that
died between the two loses nothing: the next look tells the owner from there rather than sending it again. Where not even
the row knows, because the answer to a write never came, ESPN's roster is asked first. Both go for a look after the window
has closed too, until the day is over: it makes no move any more, and only tells.

`windows` is the one statement of when each may run: the desks and Dime show the same times.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Any, AsyncIterator, Container, Iterable, Mapping, Optional, Sequence

from metrics_client import check, in_a_row, metric

from core import locks
from cv_core import notifications
from cv_core.alert_channels import AUTO_LINEUP, LINEUP_ALERT, OFF, Kind, channel_for
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.players import Player
from cv_core.db.models.notifications import NotificationLog
from cv_core.db.models.teams import Team
from cv_core.db.saved_teams import of_an_account, plays
from cv_core.errors import AppError, ProviderAuthError
from cv_core.logging import get_logger
from cv_core.nba_calendar import EASTERN
from cv_core.notifications import Alert, NotificationResult
from cv_core.sports import NBA
from db.base import run_db
from db.models.roster_moves import RosterMove
from schemas.common import FantasyProvider
from schemas.daily_actions import DailyActionsRunData, DailyActionsRunReq
from schemas.lineup_editor import LineupEvaluateReq, LineupEvaluationData, LineupMoveResult
from services.moves import automation_settings, move_door
from services.clients import notifier_client
from services.moves import autonomy
from services.moves.automation_settings import AutomationSettings
from services.moves.daily_actions_job import DailyActionsJob
from services.moves.lineup_editor_service import LineupEditorService, _load_team_for_job, _slot_name
from services.moves.move_door import unanswered, unanswered_rows
from services.moves.scheduled_pickup_service import et_at

log = get_logger("pre_game")

DAILY_ACTIONS, LINEUP = "daily_actions", "lineup"
# In the order they run in on a team
AUTOMATIONS = (DAILY_ACTIONS, LINEUP)

# Nothing runs earlier than this before the first tip (the most minutes a user can pick for the lineup alert)
EARLIEST = timedelta(minutes=150)
# The lineup alert and auto-lineup stop this long before it, which is also the latest that a user can have them begin
LAST_CALL = timedelta(minutes=15)
# and have this long at the least, for a team that has them begin that late: the look that a timer brings is never on the dot
SHORTEST = timedelta(minutes=5)
RETRY_AFTER = timedelta(minutes=15)
# A window this close to opening is open: the timer that brings a look runs on another machine's clock
CLOCK_SLACK = timedelta(seconds=5)
# Game days a look reads: a team that is done for today has its next time on the one after, or, where somebody ran
# that one early, the one after that
DAYS_AHEAD = 3

# A look waits this long for another process to be done with the team, and is made again a minute later after that
LOCK_WAIT_SECONDS = 60
BUSY_AGAIN = timedelta(minutes=1)
# After a look that ended in an error nobody expected
BROKEN_AGAIN = timedelta(minutes=5)

# The rows of usr.notification_log that say what became of each, and when that is the end of it for the day
LOG_TYPES: dict[str, tuple[str, ...]] = {DAILY_ACTIONS: ("daily_actions",), LINEUP: ("lineup_alert", "auto_lineup")}
SETTLED = ("sent", "skipped")
# Whose the rows of usr.roster_moves are, by their source, and how one that ESPN took reads
SOURCES = {"daily_actions": DAILY_ACTIONS, "auto": LINEUP}
TAKEN = ("applied", "applied_unverified")

# How a refused sign-in comes back: this, then a sentence that says what to check and where
AUTH_EXPIRED = f"{ProviderAuthError.error_code}: "
AUTH_HINT = "ESPN may no longer accept this league's credentials — check espn_s2, SWID and the season in Account."
AUTH_WORDS = ("auth", "expired")

RUN = metric(
    "pre_game.run", "What is done on a team before a night's first tip: its daily actions, its lineup alert or auto-lineup",
    subject="automation", alert=in_a_row(
        3, across="team", level="warning", title="Teams miss their lineup or daily actions before the tip",
        do="Look at the api service's log for pre_game and at the writer's. A team is tried again every 15 minutes until "
           "its time is over."))
LAST_NIGHT = check(
    "pre_game.night", "Every team with an automation on was looked at before the last night's first tip", level="warning",
    title="Teams weren't looked at before last night's games",
    do="The teams are in the point's detail. Nothing brought a look: see whether the flows service holds their timers (the "
       "Team object in Restate's UI).")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------- when (pure) ------------------------------- #


@dataclass(frozen=True)
class Window:
    """When an automation may run on a game day, both ends included."""

    opens: datetime
    closes: datetime


def windows(on: AutomationSettings, tip_at: datetime) -> dict[str, Window]:
    """The window of each automation that is on, on a day whose first tip is `tip_at`."""
    out: dict[str, Window] = {}
    if on.daily_actions == autonomy.ACT:
        # A move sent after the first tip is the next day's on ESPN
        out[DAILY_ACTIONS] = Window(tip_at - EARLIEST, tip_at)
    if on.alerts:
        before = min(timedelta(minutes=on.minutes_before), EARLIEST)
        if before >= LAST_CALL:
            out[LINEUP] = Window(tip_at - before, tip_at - min(LAST_CALL, before - SHORTEST))
    return out


@dataclass(frozen=True)
class GameDay:
    day: date
    tip_at: datetime


@dataclass(frozen=True)
class Due:
    """What to run on a team now, or when to look at it next (neither: nothing is on, or no game is to come)."""

    run: tuple[str, ...] = ()
    late: tuple[str, ...] = ()                 # those of `run` whose window has closed: there is only something to tell
    next_at: Optional[datetime] = None
    game_day: Optional[GameDay] = None         # the day `run` is for


def due(on: AutomationSettings, now: datetime, game_days: Sequence[GameDay], settled: set[tuple[str, date]],
        held: Mapping[str, datetime] = {}, untold: Container[tuple[str, date]] = ()) -> Due:
    """`settled`: the days each automation is done for. `held`: one that has just failed, and when it is tried again.
    `untold`: the days one may have made moves on that its owner hasn't been told of: it is due after its window too."""
    for game_day in game_days:
        run: list[str] = []
        late: list[str] = []
        ahead: list[datetime] = []
        for kind, window in windows(on, game_day.tip_at).items():
            if (kind, game_day.day) in settled:
                continue
            opens = max(window.opens, held.get(kind, window.opens))
            if max(now, opens) > window.closes and (kind, game_day.day) not in untold:
                continue
            if now + CLOCK_SLACK < opens:
                ahead.append(opens)
                continue
            run.append(kind)
            if now > window.closes:
                late.append(kind)
        if run:
            return Due(run=tuple(kind for kind in AUTOMATIONS if kind in run), late=tuple(late), game_day=game_day)
        if ahead:
            return Due(next_at=min(ahead))
    return Due()


# ------------------------------- what the database says ------------------------------- #


@dataclass(frozen=True)
class TeamDue:
    """A team as a look finds it."""

    team: Team
    on: AutomationSettings
    due: Due
    channels: Mapping[str, Any]        # how its owner picked to hear of things (cv_core.alert_channels.channel_for)

    @property
    def user_id(self) -> int:
        return int(self.team.user_id_id)

    @property
    def at(self) -> GameDay:
        """The game day of what is due."""
        assert self.due.game_day is not None
        return self.due.game_day


def _game_days(now: datetime) -> list[GameDay]:
    """Today, when it has games, and the game days after it."""
    out: list[GameDay] = []
    day: Optional[date] = now.astimezone(EASTERN).date()
    while day is not None and len(out) < DAYS_AHEAD:
        tip = Game.get_earliest_game_time_on_date(day)
        if tip is not None:
            out.append(GameDay(day, et_at(day, tip)))
        day = Game.next_game_date_after(day)
    return out


def _settled(team_ids: Iterable[int], days: Iterable[date], statuses: Optional[Sequence[str]] = SETTLED
             ) -> dict[int, set[tuple[str, date]]]:
    """The days each automation is done for on each team. `statuses` None: the days it has any row for."""
    kind_of = {log_type: kind for kind, types in LOG_TYPES.items() for log_type in types}
    rows = NotificationLog.select(NotificationLog.team_id, NotificationLog.notification_type,
                                  NotificationLog.notification_date).where(
        NotificationLog.team_id.in_(list(team_ids)), NotificationLog.notification_date.in_(list(days)),
        NotificationLog.notification_type.in_(list(kind_of)))
    if statuses is not None:
        rows = rows.where(NotificationLog.status.in_(list(statuses)))
    out: dict[int, set[tuple[str, date]]] = {}
    for row in rows:
        out.setdefault(int(row.team_id), set()).add((kind_of[row.notification_type], row.notification_date))
    return out


def _made(team_ids: Iterable[int], day: date) -> dict[int, set[tuple[str, date]]]:
    """What has made moves on each team on a day that ESPN took, or may have taken."""
    out: dict[int, set[tuple[str, date]]] = {}
    for team_id, source, status, error in RosterMove.select(
            RosterMove.team, RosterMove.source, RosterMove.status, RosterMove.error).where(
            RosterMove.team.in_(list(team_ids)), RosterMove.nba_date == day, RosterMove.source.in_(list(SOURCES))).tuples():
        if status in TAKEN or unanswered(status, error):
            out.setdefault(int(team_id), set()).add((SOURCES[source], day))
    return out


def _on_espn(team: Team) -> bool:
    try:
        return json.loads(team.league_info).get("provider", "espn") == FantasyProvider.ESPN.value
    except (TypeError, ValueError, AttributeError):
        return False


def _switched_on(team_ids: Optional[Iterable[int]] = None) -> tuple[list[tuple[Team, AutomationSettings]],
                                                                      automation_settings.Rows]:
    """The basketball teams on ESPN, of accounts, that have anything here on: all of them or among `team_ids`. Their
    times hang on the NBA's first tip, so no other sport's team is among them."""
    query = Team.select(Team.team_id, Team.user_id, Team.league_info).where(of_an_account() & plays(NBA))
    if team_ids is not None:
        query = query.where(Team.team_id.in_(list(team_ids)))
    teams = [team for team in query.order_by(Team.team_id) if _on_espn(team)]
    rows = automation_settings.read(int(team.user_id_id) for team in teams)
    on = [(team, rows.of(int(team.user_id_id), int(team.team_id))) for team in teams]
    return [(team, s) for team, s in on if s.alerts or s.daily_actions == autonomy.ACT], rows


def read(now: datetime, team_ids: Optional[Iterable[int]] = None,
         held: Mapping[str, datetime] = {}) -> dict[int, TeamDue]:
    """What is due on every team that has anything here on, or on those among `team_ids`. Blocking DB."""
    teams, rows = _switched_on(team_ids)
    if not teams:
        return {}
    days = _game_days(now)
    done = _settled([team.team_id for team, _ in teams], [d.day for d in days])
    untold = _made([team.team_id for team, _ in teams], now.astimezone(EASTERN).date())
    out: dict[int, TeamDue] = {}
    for team, on in teams:
        team_id, user_id = int(team.team_id), int(team.user_id_id)
        account, own = rows.accounts.get(user_id), rows.teams.get((user_id, team_id))
        out[team_id] = TeamDue(team, on, due(on, now, days, done.get(team_id, set()), held, untold.get(team_id, ())), channels={
            "team": getattr(own, "channels", None), "account": getattr(account, "channels", None),
            "delivery": getattr(account, "delivery", None)})
    return out


def next_times(now: datetime) -> dict[int, datetime]:
    """When each team is due next, now for one that is. Blocking DB."""
    times = {team_id: now if found.due.run else found.due.next_at for team_id, found in read(now).items()}
    return {team_id: at for team_id, at in times.items() if at is not None}


def on_team(team_id: int) -> bool:
    """Whether the team has anything here on. Blocking DB."""
    return bool(_switched_on([team_id])[0])


# ------------------------------- a look ------------------------------- #


@dataclass(frozen=True)
class Looked:
    did: list[str] = field(default_factory=list)       # in words, for the logs
    due_at: Optional[datetime] = None                  # None: nothing is on, or no game is to come


@asynccontextmanager
async def alone_on(team_id: int) -> AsyncIterator[None]:
    """Nobody else does any of this on the team meanwhile. Raises locks.StillHeld."""
    async with locks.held(locks.PRE_GAME, team_id, wait_seconds=LOCK_WAIT_SECONDS):
        yield


async def look(team_id: int) -> Looked:
    """Run what is due on the team, and say when it is due next. Never raises."""
    try:
        found = await _read(team_id)
        if found is None:
            return Looked()
        if not found.due.run:
            return Looked(due_at=found.due.next_at)
        async with alone_on(team_id):
            return await _run_due(team_id)
    except locks.StillHeld:
        log.warning("pre_game_busy", team_id=team_id)
        return Looked(["another process has its pre-game"], _now() + BUSY_AGAIN)
    except Exception as exc:
        log.exception("pre_game_failed", team_id=team_id)
        return Looked([f"its pre-game failed: {type(exc).__name__}"], _now() + BROKEN_AGAIN)


async def _read(team_id: int, held: Mapping[str, datetime] = {}) -> Optional[TeamDue]:
    return (await run_db("pre_game.read", read, _now(), [team_id], held)).get(team_id)


async def _run_due(team_id: int) -> Looked:
    did: list[str] = []
    held: dict[str, datetime] = {}
    found = await _read(team_id)        # as whoever had the team before left it
    # Not asked again in between: a lineup that the daily actions before it made a little late is still set
    for kind in found.due.run if found is not None else ():
        assert found is not None
        outcome, settled = await {DAILY_ACTIONS: _daily_actions, LINEUP: _lineup}[kind](found)
        did.append(f"{kind}: {outcome}")
        if not settled:
            held[kind] = _now() + RETRY_AFTER
    found = await _read(team_id, held)
    if found is None:
        return Looked(did)
    return Looked(did, _now() if found.due.run else found.due.next_at)


# What became of one automation on a team: its outcome in a word, and whether that is the end of it for the day
Came = tuple[str, bool]


def _last_try(found: TeamDue, kind: str) -> bool:
    return _now() + RETRY_AFTER > windows(found.on, found.at.tip_at)[kind].closes


async def _settle_unanswered(found: TeamDue, source: str) -> Optional[str]:
    """Have ESPN's roster say whether it took what was sent today and never answered for, before anything else is made of
    it. What went wrong when the roster couldn't be read, in a word: it is asked again at the next try."""
    try:
        await move_door.settle_unanswered(found.team.team_id, found.at.day, source, partial(
            run_db, "lineup.job_team", _load_team_for_job, found.team.team_id, found.user_id))
    except ProviderAuthError:
        return None         # what comes next reads the roster as well, and tells the owner of a refused sign-in
    except Exception as exc:
        log.warning("pre_game_unanswered_unread", team_id=found.team.team_id, source=source, error=f"{type(exc).__name__}: {exc}")
        return _name(exc)
    return None


async def _tell(found: TeamDue, key: str, about: Alert) -> NotificationResult:
    return await notifier_client.alert(found.user_id, key, about)


# ---- daily actions --------------------------------------------------------------------------------


async def _daily_actions(found: TeamDue) -> Came:
    team, day = found.team, found.at.day
    unread = await _settle_unanswered(found, "daily_actions")
    before = await run_db("pre_game.actions_sent", _actions_sent, team.team_id, day)
    # Its own check of the tip keeps a late one from making anything
    made = DailyActionsRunData(outcome="failed", reason=unread) if unread else await _act(found)
    run = made.model_dump(mode="json")
    outcome, reason, error = run["outcome"], run["reason"], None
    if before is not None:
        # What went before the process that sent it died is part of today's, whatever became of the rest
        run |= {"outcome": "applied", "ir_moves": before["ir_moves"] + run["ir_moves"], "adds": before["adds"] + run["adds"]}
        outcome = "applied"
    if outcome in ("applied", "rejected"):
        sent = await _tell(found, f"daily-actions/{team.team_id}/{day}", notifications.daily_actions(team, run))
        # The moves stand whether or not its owner could be told, so that is it for today
        status, error = "sent" if sent.success and not sent.muted else "skipped", sent.error
    else:
        status, error = "failed" if outcome == "failed" else "skipped", reason or (outcome if outcome == "failed" else None)
    data = {k: run[k] for k in ("outcome", "ir_moves", "adds", "open_spots")} | {
        k: run[k] for k in ("reason", "held") if run[k]}
    await _keep(found, "daily_actions", status, data, error)
    return _came(found, DAILY_ACTIONS, outcome, reason, status)


async def _act(found: TeamDue) -> DailyActionsRunData:
    try:
        resp = await DailyActionsJob.run(DailyActionsRunReq(
            team_id=found.team.team_id, user_id=found.user_id, nba_date=found.at.day))
        return resp.data or DailyActionsRunData(outcome="failed", reason="no answer")
    except Exception as exc:
        log.exception("daily_actions_raised", team_id=found.team.team_id)
        return DailyActionsRunData(outcome="failed", reason=_name(exc))


def _actions_sent(team_id: int, day: date) -> Optional[dict[str, list[dict[str, Any]]]]:
    """The IR moves and pickups that ESPN took from today's daily actions, as the alert has them. Only read while the day
    isn't settled, so there are some only when the process that sent them died."""
    rows = _sent(team_id, day, "daily_actions")
    if not rows:
        return None
    ir_moves = [move for row in rows if row.kind == "lineup" for move in row.moves]
    return {
        "ir_moves": _as_results(ir_moves),
        "adds": [{"player": {"name": move.get("name")}, "verified": row.status == "applied"}
                 for row in rows if row.kind == "transaction" for move in row.moves if move.get("action") == "add"],
    }


# ---- the lineup alert and auto-lineup -------------------------------------------------------------


async def _lineup(found: TeamDue) -> Came:
    team, day, auto = found.team, found.at.day, found.on.auto_lineup
    if not auto and channel_for(LINEUP_ALERT, **found.channels) == OFF:
        # The suggestions are all this team gets, and its owner picked them Off: there is nothing to work out
        await _keep(found, "lineup_alert", "skipped", {"reason": "muted"}, None)
        return _came(found, LINEUP, "muted", None, "skipped")

    unread = await _settle_unanswered(found, "auto")
    got = await run_db("pre_game.lineup_sent", _lineup_sent, team.team_id, day)
    if got is None and unread:
        got = LineupEvaluationData(outcome="failed", reason=unread)
    elif got is None and LINEUP in found.due.late:
        got = await run_db("pre_game.lineup_unanswered", _lineup_unanswered, team.team_id, day)
    elif got is None:
        got = await _evaluate(found)
    moves = [move.model_dump(mode="json") for move in got.moves]
    unfilled = [player.model_dump(mode="json") for player in got.unfilled]
    tip, key = found.at.tip_at.astimezone(EASTERN).time(), f"lineup/{team.team_id}/{day}/{got.outcome}"
    data: dict[str, Any] = {"moves": moves, "unfilled": unfilled}
    if got.outcome not in ("planned", "applied"):
        data["outcome"] = got.outcome
    if got.reason:
        data["reason"] = got.reason
    if got.verified is not None:
        data["verified"] = got.verified

    log_type, status, error = "lineup_alert", "skipped", got.reason
    if got.outcome == "applied":
        sent = await _tell(found, key, notifications.auto_lineup(team, moves, unfilled, tip, verified=got.verified))
        # The lineup is set whether or not its owner could be told, so that is it for today
        log_type, status, error = "auto_lineup", "sent" if sent.success and not sent.muted else "skipped", sent.error
    elif got.outcome == "noop":
        data = {"reason": "nothing_actionable"}
    elif got.outcome == "planned" or got.outcome == "rejected" or (
            got.outcome == "failed" and moves and _last_try(found, LINEUP)):
        # Asked to set the lineup, it is `planned` only while roster writes are off everywhere: auto-lineup's alert all the same
        kind = AUTO_LINEUP if auto else LINEUP_ALERT
        sent = await _tell(found, key, notifications.lineup_alert(
            team, moves, unfilled, tip, kind=kind,
            extra_lines=None if got.outcome == "planned" else _why_not(got.reason or got.outcome),
        ) if moves else _unread_alert(team, kind, got.reason or got.outcome))
        status, error = "skipped" if sent.muted else "sent" if sent.success else "failed", sent.error
    elif got.outcome == "failed":
        status, error = "failed", got.reason or got.outcome
    await _keep(found, log_type, status, data, error)
    return _came(found, LINEUP, got.outcome, got.reason, status)


async def _evaluate(found: TeamDue) -> LineupEvaluationData:
    try:
        resp = await LineupEditorService.evaluate(LineupEvaluateReq(
            team_id=found.team.team_id, user_id=found.user_id, nba_date=found.at.day, apply=found.on.auto_lineup))
        return resp.data or LineupEvaluationData(outcome="failed", reason="no answer")
    except ProviderAuthError as exc:        # ESPN refused the sign-in before there was a board to plan on
        return LineupEvaluationData(outcome="rejected", reason=f"{AUTH_EXPIRED}{exc.message}")
    except AppError as exc:         # the board couldn't be read, or priced
        log.warning("lineup_evaluate_failed", team_id=found.team.team_id, error=f"{exc.error_code}: {exc.message}")
        return LineupEvaluationData(outcome="failed", reason=_name(exc))
    except Exception as exc:
        log.exception("lineup_evaluate_raised", team_id=found.team.team_id)
        return LineupEvaluationData(outcome="failed", reason=_name(exc))


def _why_not(reason: str) -> list[str]:
    """What the owner is told of moves that auto-lineup couldn't make."""
    lines = [f"Auto-lineup could not apply these moves: {reason.removeprefix(AUTH_EXPIRED)}"]
    if not reason.startswith(AUTH_EXPIRED) and any(word in reason.lower() for word in AUTH_WORDS):
        lines.append(AUTH_HINT)
    return lines


def _unread_alert(team: Team, kind: Kind, reason: str) -> Alert:
    """That there is no lineup for today, because the league's sign-in no longer opens it."""
    name = json.loads(team.league_info).get("team_name") or "your team"
    why = f"{reason.removeprefix(AUTH_EXPIRED).rstrip('.')}."
    missing = "Auto-lineup couldn't set today's lineup" if kind == AUTO_LINEUP else "There are no lineup suggestions for today"
    return {
        "kind": kind, "team_id": int(team.team_id), "title": f"Court Vision couldn't read {name}'s lineup",
        "line": f"{why} {missing}.",
        "body": "\n".join([f"Team: {name}", "", f"{missing}, because ESPN refused the league's sign-in.", "", why, "",
                           notifications.SIGNATURE]),
        "url": "/account", "tag": f"lineup:{team.team_id}"}


def _lineup_sent(team_id: int, day: date) -> Optional[LineupEvaluationData]:
    """What auto-lineup already set today, as its answer had it. Only read while the day isn't settled, so there is
    something only when the process that set it died."""
    rows = _sent(team_id, day, "auto")
    if not rows:
        return None
    return LineupEvaluationData(outcome="applied", verified=rows[-1].status == "applied", audit_id=rows[-1].id, moves=[
        LineupMoveResult(**move) for move in _as_results([m for row in rows for m in row.moves])])


def _lineup_unanswered(team_id: int, day: date) -> LineupEvaluationData:
    """The lineup that was on its way when the time for it ended, and that ESPN's roster doesn't show."""
    rows = unanswered_rows(team_id, day, "auto")
    if not rows:
        return LineupEvaluationData(outcome="noop")
    return LineupEvaluationData(outcome="failed", reason="ESPN's answer never came. Check your lineup.", moves=[
        LineupMoveResult(**move) for move in _as_results(rows[0].moves)])


# ---- shared ---------------------------------------------------------------------------------------


def _sent(team_id: int, day: date, source: str) -> list[RosterMove]:
    """What ESPN took from one of these on a day, oldest first."""
    return list(RosterMove.select().where(
        RosterMove.team == team_id, RosterMove.nba_date == day, RosterMove.source == source,
        RosterMove.status.in_(TAKEN)).order_by(RosterMove.id))


def _as_results(moves: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Slot moves of usr.roster_moves, with the names and slots an alert says."""
    ids = [move["player_id"] for move in moves]
    names = dict(Player.select(Player.espn_id, Player.name).where(Player.espn_id.in_(ids)).tuples()) if ids else {}
    return [{"player_id": move["player_id"], "name": names.get(move["player_id"], str(move["player_id"])),
             "from_slot_id": move["from_slot_id"], "from_slot": _slot_name(move["from_slot_id"]),
             "to_slot_id": move["to_slot_id"], "to_slot": _slot_name(move["to_slot_id"]),
             "role": move.get("role") or "shift", "note": move.get("note")} for move in moves]


def _name(exc: Exception) -> str:
    return exc.error_code if isinstance(exc, AppError) else type(exc).__name__


async def _keep(found: TeamDue, log_type: str, status: str, data: Mapping[str, Any], error: Optional[str]) -> None:
    await run_db("pre_game.keep", _keep_row, found.user_id, found.team.team_id, log_type, found.at.day, status,
                 json.dumps(data), error)


def _keep_row(user_id: int, team_id: int, log_type: str, day: date, status: str, data: str, error: Optional[str]) -> None:
    """The team's row for the day, over the one a failed try left."""
    now = _now().replace(tzinfo=None)       # the table's times are UTC without a zone
    said: dict[Any, Any] = {NotificationLog.status: status, NotificationLog.alert_data: data, NotificationLog.error_message: error,
                            NotificationLog.sent_at: now if status == "sent" else None}
    (NotificationLog.insert({**said, NotificationLog.user: user_id, NotificationLog.team_id: team_id,
                             NotificationLog.notification_type: log_type, NotificationLog.notification_date: day,
                             NotificationLog.created_at: now})
     .on_conflict(conflict_target=[NotificationLog.user, NotificationLog.team_id, NotificationLog.notification_type,
                                   NotificationLog.notification_date], update=said)
     .execute())


def _came(found: TeamDue, kind: str, outcome: str, reason: Optional[str], status: str) -> Came:
    """Record how it went. A reason goes with the point only where it is a word of our own, not a sentence of the writer's."""
    about: dict[str, Any] = {"automation": kind, "team": int(found.team.team_id)}
    if outcome == "failed":
        RUN.failed("ESPN or the writer didn't take it" if not reason or " " in reason else reason, **about)
    elif status == "failed":
        RUN.failed("its owner couldn't be told", **about)
    elif outcome == "rejected":
        RUN.refused("sign-in expired" if (reason or "").startswith(AUTH_EXPIRED) else "ESPN said no", **about)
    elif outcome == "skipped":
        RUN.refused(reason or "skipped", **about)
    else:
        RUN.ok(**about)
    log.info("pre_game_run", automation=kind, team_id=int(found.team.team_id), day=found.at.day.isoformat(), outcome=outcome,
             reason=reason, status=status)
    return outcome, status in SETTLED


# ------------------------------- the morning after ------------------------------- #


def check_last_night(now: datetime) -> None:
    """Say whether any team that had something on wasn't looked at before last night's first tip: a timer that was lost
    makes no noise of its own. A team whose settings have changed since is left out. Blocking DB."""
    night = now.astimezone(EASTERN).date() - timedelta(days=1)
    tip = Game.get_earliest_game_time_on_date(night)
    if tip is None:
        return
    teams, rows = _switched_on()
    looked = _settled([team.team_id for team, _ in teams], [night], statuses=None)
    missed: list[int] = []
    for team, on in teams:
        team_id, user_id = int(team.team_id), int(team.user_id_id)
        saved = [row.updated_at for row in (rows.accounts.get(user_id), rows.teams.get((user_id, team_id))) if row is not None]
        if any((kind, night) not in looked.get(team_id, set()) and all(at < window.opens.replace(tzinfo=None) for at in saved)
               for kind, window in windows(on, et_at(night, tip)).items()):
            missed.append(team_id)
    LAST_NIGHT(not missed, saw=len(missed), why=f"{len(missed)} teams", night=night, detail={"teams": missed})
