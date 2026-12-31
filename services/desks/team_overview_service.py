"""
Every team in the account in one read (the all-teams home desk, step 1).

    GET /teams/overview  ->  overview(user_id)

For each of the user's teams, side by side, the league is read once, from our own copy of it
(services/leagues/league_reader.py), and the board, the free agents, the matchup and the league's projection are drawn
from that, with no read of ESPN. A Yahoo team, and a league the copy can't answer for, is read from the provider:

- the Week desk's daily actions (`DailyActionsService.read`: one board read and the
  free-agent pool), each judged against the team's automation levels (`judge`), which
  gives the team its one state (`state_of`);
- the matchup, read from the provider once and shared by the live score
  (`MatchupService.get_live_matchup_by_team_id`, through services/leagues/matchup_hold.py) and
  the week's days (`MatchupService.weekly_of`);
- the league's projection for the record, standing, playoff odds and this matchup's win
  chance (`league_projection`), kept SEASON_TTL and never waited on for long; where it has
  no win chance (a categories league, another provider, a league still being projected) both
  rosters' games left priced by the pricing engine give one (`services.numbers.matchup_whatif`, a game
  in progress counting for what is left of it), else none is shown;
- what is scheduled next: the day's auto-lineup, a pending pickup, a lane's next
  decision, Dime's next check-in.

The teams come most pressing first (`order_of`): what the user could do on a team, weighed
by how much its week is still in play. A team with nothing to do, or whose week is all but
settled, goes to the bottom.

What keeps it honest and cheap:

- **One team never fails the others.** A team whose board can't be read is `cant_read`
  with its own error; any other block that fails is None and named in `missing`.
- **Covered means an automation is set to make the move, and can.** A lineup move is
  covered by auto-lineup only before its window closes on a day it hasn't run. A ruling is
  answered once, when our verdict changes: the late-scratch swap covers it for
  SWAP_ANSWERS_WITHIN of that change (and not once the team's swaps for the day are spent,
  or it already answered or failed for that player), Dime's event check-in for
  DIME_ANSWERS_WITHIN. After that only a scheduled check-in of Dime's before the lock
  does. Nothing covers a move once the lock is ESCALATE_BEFORE_LOCK away or the team
  can't be written. Otherwise it needs the user.
- **A healthy player on IR who plays today is a lineup move too** (`sits_on_ir`): his night
  is lost while he sits there, so taking him off IR is due at his tip and needs the user
  unless Daily actions at Act has yet to make its one pass of the day, or a check-in of
  Dime's comes before that tip. With the roster full nobody can send it, so it is the
  user's. One who doesn't play today stays an optional move.
- **Tonight's box scores are tonight's.** The live matchup lays one day of box scores over
  its stored baseline, and while that baseline lags ESPN's day it is an earlier day's
  (`LiveMatchupData.game_date`). They mark the seats and score today only when that day is
  the board's.
- **Bounded.** TEAMS_AT_ONCE teams are read at a time, so an account with more teams than
  that waits for a seat. League projections are made side by side, each team's own: the
  process's ESPN slots bound what they read there and its CPU pool (two workers) their simulations.
  A read waits SEASON_BUDGET for one before answering without it (`season_state:
  pending`), leaving it to finish for the next read. Each build logs how long it and each
  team took (`teams_overview_built`).
- **Kept briefly.** The whole answer is kept OVERVIEW_TTL per user and each team's week
  WEEK_TTL, both dropped by any provider write (core/inflight.py's write epoch), so a move
  sent from a desk shows on the next read, and by a new version of our copy of a league, so
  one made in ESPN shows to the page that was told of it. A league projection is kept SEASON_TTL and
  handed to the other worker processes through Redis (`_share_season`), so a reload that
  lands on another process finds it instead of making it again; without Redis each process
  keeps its own.

Never writes, and spends nothing on AI.
"""

from __future__ import annotations

import asyncio
import json
import time as clock
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Sequence

from services.leagues.owned_teams import OwnedTeamContext, ensure_team_owned, load_owned_league_info
from core import shared_state
from cv_core.errors import AppError
from core.inflight import InFlight, write_epoch
from cv_core.logging import get_logger
from cv_core.sports import NBA, sport_of
from core.settings import settings
from db.base import run_db
from cv_core.db.models.nba.games import Game
from db.models.roster_moves import COUNTED_AUTO_STATUSES
from cv_core.db.models.teams import Team
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.daily_actions import DailyAction, DailyActionsData
from schemas.lineup_editor import LineupPlayer, LineupState
from schemas.team_overview import (
    OverviewAutomation,
    OverviewCategories,
    OverviewDay,
    OverviewError,
    OverviewItem,
    OverviewMatchup,
    OverviewNext,
    OverviewSeason,
    OverviewSeat,
    OverviewTonight,
    TeamOverview,
    TeamsOverviewData,
)
from services.moves import automation_settings, pre_game
from services.leagues import league_reader, matchup_hold
from services.numbers import matchup_whatif
from services.moves import autonomy, levels
from services.dime import checkins
from services.moves.automations import _pending_pickups, _todays_writes
from services.nba.availability_service import AvailabilityService
from services.moves.daily_actions_service import DailyActionsService
from services.numbers.league_projection_service import LeagueProjectionUnavailable, league_projection
from services.leagues.league_reader import LeagueNow
from services.leagues.lineup_planner import OUT_STATUSES
from services.leagues.matchup_days import counts_for_the_day, matchup_today
from services.numbers.matchup_odds import closeness, decided
from services.desks.matchup_service import MatchupService
from services.leagues.providers import unavailable_message
from services.moves.scheduled_pickup_service import et_at
from services.sports import BASKETBALL, facts_of
from services.moves.stream_lane_service import StreamLaneService
from cv_core.espn_vocab import MAY_SIT_STATUSES

log = get_logger("team_overview")

# Teams read side by side, so an account of up to six reads its teams in one wave rather than
# waiting on the first teams' league projections. A team our copy can't answer for is three ESPN reads at
# once (board, free-agent pool, matchup) and each worker process holds eight in flight for every user, a read
# failing after five seconds in the queue: six teams ask for eighteen, a few rounds of reads, so
# another desk on the same process waits a moment at most (the other processes aren't touched)
TEAMS_AT_ONCE = 6
# An automation that hasn't made its lineup move this close to the lock isn't counted on
ESCALATE_BEFORE_LOCK = timedelta(minutes=10)
# A ruling is answered once, when our verdict changes (a flow per change, services/steps/late_scratch_flow.py,
# read against every team that reacts). The swap is a board read and a write after that, so even
# behind an injury report's worth of changes it lands in minutes; a scratch still on the board this
# long after the change is one it did not make
SWAP_ANSWERS_WITHIN = timedelta(minutes=5)
# Dime's event check-in starts at the change, after a check-in already running, or is folded into a
# scheduled one opening within AUTOPILOT_EVENT_FOLD_MINUTES (20), and then has to run
DIME_ANSWERS_WITHIN = timedelta(minutes=25)
# With no box score to say so, a game that tipped this long ago is over
GAME_SURELY_OVER = timedelta(hours=3)
OVERVIEW_TTL = 20.0
WEEK_TTL = 300.0
SEASON_TTL = 1800.0
# A league that can't be projected (its format) is asked again after SEASON_TTL; a failed read sooner
SEASON_RETRY = 120.0
SEASON_BUDGET = 1.5
MAX_KEPT = 512

SCRATCH, START, IR_OUT = "scratch", "start", "ir_out"
LINEUP_KINDS = (SCRATCH, START)
# What Court Vision makes of the list at daily_actions `act`: IR moves and open-spot adds, never a drop
ACT_KINDS = ("ir_in", "ir_out", "add")
FAILED_STATUSES = ("rejected", "failed")
MAY_SIT = MAY_SIT_STATUSES
MARKS = ("live", "later", "final", "questionable", "out", "idle", "empty")
STATES = ("needs_you", "your_call", "set", "autopilot", "cant_read")
_STATE_ORDER = {"needs_you": 0, "cant_read": 1, "your_call": 2, "set": 3, "autopilot": 4}
# The order of the teams (`attention_of`): an optional move weighs half of one only the user will
# make, a move due inside SOON a quarter more, and a lopsided week down to STAKES_FLOOR of a coin flip
YOUR_CALL = 0.5
NEEDS_SOON = 1.25
SOON = timedelta(hours=1)
STAKES_FLOOR = 0.25
_STANDING_ORDER = {"needs_you": 0, "your_call": 1, "covered": 2}
_FAR = datetime.max.replace(tzinfo=timezone.utc)


# ------------------------------- the rules (pure) ------------------------------- #


@dataclass(frozen=True)
class Rules:
    """What a team's automations will do today, as far as the items' standing depends on it."""

    can_write: bool = False                           # the board can be written at all
    late_scratch: str = autonomy.OFF                  # the levels the list's moves fall under
    daily_actions: str = autonomy.OFF
    # when Daily actions at Act makes its one pass today; None when it isn't at Act, on a day without
    # games, or for a board on another day
    actions_due_at: Optional[datetime] = None
    fill_applies: bool = False                        # auto-lineup writes this team's fill
    fill_ran: bool = False                            # and has today (applied, or nothing to move)
    fill_opens_at: Optional[datetime] = None          # its window; None on a day without games
    fill_closes_at: Optional[datetime] = None
    dime_acts: frozenset[str] = frozenset()           # the rows Dime sends itself
    next_checkin_at: Optional[datetime] = None        # Dime's next scheduled check-in
    fill_failed: bool = False                         # the fill's write today was refused or failed
    scratch_failed: frozenset[int] = frozenset()      # NBA ids whose late-scratch swap today was, too
    scratch_answered: frozenset[int] = frozenset()    # NBA ids it already swapped for today (once a player)
    scratch_spent: bool = False                       # the team's swaps for the day are used up, or unread
    # NBA id -> when our verdict on him last changed: what the swap and Dime's event check-in answer
    ruled_at: Mapping[int, datetime] = field(default_factory=dict)


def tip_at(nba_date: Optional[str], hhmm: Optional[str]) -> Optional[datetime]:
    """An ET tip-off ("19:30") on the board's day, as UTC."""
    if not nba_date or not hhmm:
        return None
    try:
        hour, minute = (int(x) for x in hhmm.split(":")[:2])
        return et_at(date.fromisoformat(nba_date), time(hour, minute))
    except ValueError:
        return None


def sits_on_ir(action: DailyAction) -> bool:
    """A healthy player on IR whose game is today (the row carries his tip only then): his night
    is lost while he sits there, so taking him off IR is a lineup move, due at that tip."""
    return action.kind == IR_OUT and bool(action.game_time_et)


def _start_of(state: LineupState, p: Any) -> Optional[datetime]:
    """When the game that locks a player starts, on its own date where he has one (a football week holds
    several)."""
    return tip_at(getattr(p, "game_date", None) or state.nba_date, p.game_time_et)


def lock_of(action: DailyAction, state: LineupState) -> Optional[tuple[datetime, str]]:
    """The tip that takes a lineup move away: the earliest among the players it moves (a seat
    locks when its holder's game starts), and his own for a healthy player on IR who plays
    today, with its Eastern clock. Other kinds have none."""
    if action.kind not in LINEUP_KINDS and not sits_on_ir(action):
        return None
    by_id = {p.player_id: p for p in state.players}
    tips = [(at, p.game_time_et) for m in action.moves
            if (p := by_id.get(m.player_id)) is not None and p.has_game_today and p.game_time_et
            and (at := _start_of(state, p)) is not None]
    if not tips and action.game_time_et:
        at = tip_at(action.game_date or state.nba_date, action.game_time_et)
        tips = [(at, action.game_time_et)] if at is not None else []
    return min(tips) if tips else None


def judge(action: DailyAction, deadline: Optional[datetime], rules: Rules, now: datetime
          ) -> tuple[str, Optional[str]]:
    """An item's standing and, when covered, the automation set to make it."""
    kind = action.kind
    if kind in LINEUP_KINDS:
        cover: Optional[str] = None
        ruled = action.counterpart.nba_player_id if action.counterpart is not None else None
        changed = rules.ruled_at.get(ruled) if ruled is not None else None
        since = now - changed if changed is not None else None       # None: no change of ours to answer
        if (rules.fill_applies and not rules.fill_ran and not rules.fill_failed
                and rules.fill_closes_at is not None and now < rules.fill_closes_at):
            cover = "auto_lineup"                  # the fill benches a starter we ruled out, too
        elif (kind == SCRATCH and autonomy.LATE_SCRATCH in rules.dime_acts
              and since is not None and since < DIME_ANSWERS_WITHIN):
            cover = "dime"                         # the event check-in his ruling started
        elif (kind == SCRATCH and rules.late_scratch == autonomy.ACT and not rules.scratch_spent
              and ruled not in rules.scratch_failed and ruled not in rules.scratch_answered
              and since is not None and since < SWAP_ANSWERS_WITHIN):
            cover = "late_scratch"                 # the swap his ruling started, still on its way
        elif (autonomy.LINEUP in rules.dime_acts and rules.next_checkin_at is not None
              and deadline is not None and rules.next_checkin_at < deadline):
            cover = "dime"                         # a scheduled check-in sets the lineup before the lock
        if cover is not None and deadline is not None and now >= deadline - ESCALATE_BEFORE_LOCK:
            cover = None
        if cover is not None and rules.can_write:
            return "covered", cover
        return "needs_you", None
    if sits_on_ir(action):
        cover = None
        if action.blocked_reason is None:          # with the roster full only the user can open a seat
            if autonomy.DAILY_ACTIONS in rules.dime_acts:      # the team is Dime's: the pass skips it
                if (rules.next_checkin_at is not None and deadline is not None
                        and rules.next_checkin_at < deadline):
                    cover = "dime"
            elif (rules.daily_actions == autonomy.ACT and rules.actions_due_at is not None
                  and now < rules.actions_due_at):
                cover = "daily_actions"            # its one pass of the day is still to come
        if cover is not None and deadline is not None and now >= deadline - ESCALATE_BEFORE_LOCK:
            cover = None
        if cover is not None and rules.can_write:
            return "covered", cover
        return "needs_you", None
    if rules.can_write and action.blocked_reason is None:     # a blocked row is a move nobody can send as it is
        if autonomy.DAILY_ACTIONS in rules.dime_acts:
            return "covered", "dime"
        if rules.daily_actions == autonomy.ACT and kind in ACT_KINDS:
            return "covered", "daily_actions"
    return "your_call", None


def state_of(items: Sequence[OverviewItem], *, autopilot: bool) -> str:
    """The team's one state. `autopilot`: the switch is on and Dime's check-ins run."""
    if any(i.standing == "needs_you" for i in items):
        return "needs_you"
    if autopilot:
        return "autopilot"
    if any(i.standing == "your_call" for i in items):
        return "your_call"
    return "set"


def items_of(data: DailyActionsData, rules: Rules, now: datetime) -> list[OverviewItem]:
    """The day's actions with their standing: what needs the user first, soonest lock first."""
    state = data.lineup
    out: list[OverviewItem] = []
    for action in data.actions:
        at, hhmm = (state is not None and lock_of(action, state)) or (None, None)
        standing, cover = judge(action, at, rules, now)
        out.append(OverviewItem(standing=standing, covered_by=cover, deadline_et=hhmm,
                                deadline_at=at, action=action))
    out.sort(key=lambda i: (_STANDING_ORDER[i.standing], i.deadline_at or _FAR))
    return out


# ------------------------------- tonight (pure) ------------------------------- #


def game_states(rosters: Iterable[Any]) -> tuple[dict[int, Any], dict[str, int]]:
    """Tonight's box scores off a live matchup's rosters: each player's own row by ESPN id, and each
    NBA team's game status (1 scheduled, 2 on, 3 final) as its rostered players' rows say."""
    rows: dict[int, Any] = {}
    teams: dict[str, int] = {}
    for p in rosters:
        live = getattr(p, "live", None)
        if live is None:
            continue
        rows[p.player_id] = live
        teams[p.team] = max(teams.get(p.team, 0), int(live.game_status))
    return rows, teams


def mark_of(p: LineupPlayer, status: Optional[int], tip: Optional[datetime], now: datetime,
            surely_over: timedelta = GAME_SURELY_OVER) -> str:
    """A player's mark tonight. `status` is his game's (his own box score row, else a teammate's);
    without one a game that has tipped is on until it is surely over."""
    if not p.has_game_today:
        return "idle"
    if (p.injury_status or "ACTIVE").upper() in OUT_STATUSES:
        return "out"
    if status == 3:
        return "final"
    if status == 2:
        return "live"
    if p.game_started:
        return "final" if tip is not None and now - tip >= surely_over else "live"
    if (p.injury_status or "ACTIVE").upper() in MAY_SIT:
        return "questionable"
    return "later"


def tonight_of(state: LineupState, rows: Mapping[int, Any], teams: Mapping[str, int], now: datetime, *,
               points_league: bool) -> OverviewTonight:
    """The board as the desk draws it: the starting seats in order (empty ones included), the
    bench and IR, each player's mark, and the next tip that locks anyone."""

    facts = facts_of(state)
    off = {facts.sport.bench_slot_id, facts.sport.ir_slot_id}

    def seat(p: LineupPlayer) -> OverviewSeat:
        live = rows.get(p.player_id)
        status = int(live.game_status) if live is not None else teams.get(p.team)
        mark = mark_of(p, status, _start_of(state, p), now, facts.surely_over)
        scored = live is not None and int(live.game_status) >= 2 and points_league
        return OverviewSeat(
            slot_id=p.lineup_slot_id, slot=p.lineup_slot, mark=mark, player_id=p.player_id,
            nba_player_id=p.nba_player_id, name=p.name, team=p.team, injury_status=p.injury_status,
            opponent=p.opponent, game_time_et=p.game_time_et, game_date=p.game_date, points=float(live.live_fpts) if scored else None,
        )

    held: dict[int, list[LineupPlayer]] = {}
    for p in state.players:
        held.setdefault(p.lineup_slot_id, []).append(p)
    seats: list[OverviewSeat] = []
    for slot in state.slots:
        if slot.slot_id in off:
            continue
        holders = held.get(slot.slot_id, [])
        seats += [seat(p) for p in holders]
        seats += [OverviewSeat(slot_id=slot.slot_id, slot=slot.slot, mark="empty")
                  for _ in range(max(0, slot.count - len(holders)))]
    if not state.slots:      # a board that sent no slot rows: the players it has, in slot order
        seats = [seat(p) for p in sorted(state.players, key=lambda p: p.lineup_slot_id)
                 if p.lineup_slot_id not in off]

    counts = {m: 0 for m in MARKS}
    for s in seats:
        counts[s.mark] += 1
    scores = [s.points for s in seats if s.points is not None]
    to_come = [(at, p.game_time_et) for p in state.players
               if p.lineup_slot_id != facts.sport.ir_slot_id and p.has_game_today and not p.game_started
               and p.game_time_et and (at := _start_of(state, p)) is not None]
    next_lock = min(to_come) if to_come else None
    return OverviewTonight(
        first_tip_et=state.first_game_time_et, next_lock_et=next_lock and next_lock[1],
        next_lock_at=next_lock and next_lock[0], seats=seats,
        bench=[seat(p) for p in held.get(facts.sport.bench_slot_id, [])],
        ir=[seat(p) for p in held.get(facts.sport.ir_slot_id, [])],
        counts=counts, points=round(sum(scores), 1) if scores else None,
    )


# ------------------------------- the matchup and its week (pure) ------------------------------- #


def _starts(p: Any) -> bool:
    return getattr(p, "lineup_slot", None) not in ("BE", "IR")


def points_today(roster: Iterable[Any]) -> float:
    """What the starters have scored tonight: the live score's own rule (in progress and final)."""
    return round(sum(float(p.live.live_fpts) for p in roster
                     if _starts(p) and getattr(p, "live", None) is not None and p.live.game_status >= 2), 1)


def matchup_of(live: Any, win_chance: Optional[float]) -> OverviewMatchup:
    """`win_chance` is the league projection's, or the pricing engine's (`services.numbers.matchup_whatif`);
    None shows none."""
    cats = live.category_comparison
    projected = getattr(live, "projection_available", True)
    return OverviewMatchup(
        matchup_period=live.matchup_period, start=live.matchup_period_start, end=live.matchup_period_end,
        opponent_name=live.opponent_team.team_name, your_score=live.your_team.current_score,
        opponent_score=live.opponent_team.current_score,
        your_projected=live.your_team.projected_score if projected else None,
        opponent_projected=live.opponent_team.projected_score if projected else None,
        scoring_format=live.scoring_format,
        categories=OverviewCategories(wins=cats.wins, losses=cats.losses, ties=cats.ties) if cats else None,
        win_chance=win_chance,
    )


def _could_play(roster: Iterable[Any], on_ir: set[int], seats: Optional[int]) -> int:
    n = sum(1 for p in roster if p.has_game and p.player_id not in on_ir
            and (p.injury_status or "ACTIVE").upper() not in OUT_STATUSES)
    return min(n, seats) if seats else n


def week_of(days: Sequence[Any], live: Any, seats: Optional[int]) -> list[OverviewDay]:
    """The matchup's days for the row's strip: each side's points on the days played, and its
    games on every day. `days` are the weekly matchup's (`WeeklyMatchupData.days`); `live` is
    the live matchup, for today's points (when its box scores are today's) and who starts tonight;
    `seats` caps a count taken off a whole roster at the league's starting seats."""
    points_league = live.scoring_format == "points"
    sides = (live.your_team.roster, live.opponent_team.roster)
    starters = [{p.player_id for p in roster if _starts(p)} for roster in sides]
    on_ir = [{p.player_id for p in roster if getattr(p, "lineup_slot", None) == "IR"} for roster in sides]
    out: list[OverviewDay] = []
    for d in days:
        teams = (d.your_team, d.opponent_team)
        if d.day_type == "future":
            games = [_could_play(t.roster, on_ir[i], seats) for i, t in enumerate(teams)]
            out.append(OverviewDay(date=d.date, kind="future", your_games=games[0], opponent_games=games[1]))
            continue
        if d.day_type == "today":
            games = [sum(1 for p in t.roster if p.had_game and p.player_id in starters[i])
                     for i, t in enumerate(teams)]
            # the box scores are one day's, and not this one while the matchup's baseline lags
            tonights = getattr(live, "game_date", None) == d.date
            scored = [points_today(roster) for roster in sides] if points_league and tonights else [None, None]
            out.append(OverviewDay(date=d.date, kind="today", your_points=scored[0], opponent_points=scored[1],
                                   your_games=games[0], opponent_games=games[1]))
            continue
        games, estimated = [], False
        for t in teams:
            dated = t.roster_source != "current"
            n = sum(1 for p in t.roster if p.had_game and (not dated or counts_for_the_day(p)))
            if not dated:
                estimated = True
                n = min(n, seats) if seats else n
            games.append(n)
        scored = [round(float(t.total_fpts), 1) if points_league and t.total_fpts is not None else None
                  for t in teams]
        out.append(OverviewDay(date=d.date, kind="past", your_points=scored[0], opponent_points=scored[1],
                               your_games=games[0], opponent_games=games[1], estimated=estimated))
    return out


def starting_seats(state: Optional[LineupState]) -> Optional[int]:
    """The league's starting seats, off the board; None without one."""
    if state is None:
        return None
    active = sport_of(state).active_slot_ids
    n = sum(int(v) for k, v in state.slot_counts.items() if int(k) in active)
    return n or None


# ------------------------------- the season (pure) ------------------------------- #


def _field(row: Any, key: str) -> Any:
    return row.get(key) if isinstance(row, Mapping) else getattr(row, key, None)


def season_of(projection: Mapping[str, Any], as_of: datetime, matchup_period: Optional[int] = None
              ) -> tuple[Optional[OverviewSeason], Optional[float]]:
    """The user's own line of a league projection, and the win chance of matchup `matchup_period`
    (the live one): None when the projection's current matchup is another, as one kept across the
    turn of a matchup period still is."""
    mine = next((t for t in projection.get("teams") or [] if _field(t, "mine")), None)
    if mine is None:
        return None, None
    current = next((m for m in projection.get("matchups") or [] if _field(m, "status") == "current"), None)
    if current is not None and _field(current, "matchup") != matchup_period:
        current = None
    season = OverviewSeason(
        wins=_field(mine, "wins") or 0, losses=_field(mine, "losses") or 0, ties=_field(mine, "ties") or 0,
        standing=_field(mine, "standing"), teams=projection.get("teams_count") or 0,
        playoff_teams=projection.get("playoff_teams") or 0, playoff_odds=_field(mine, "playoff_odds"), as_of=as_of,
    )
    return season, (_field(current, "win_chance") if current is not None else None)


# ------------------------------- what's next (pure) ------------------------------- #


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def next_of(now: datetime, *, fill_at: Optional[datetime] = None, pickups: Sequence[Any] = (),
            lanes: Sequence[Any] = (), checkin: Any = None) -> Optional[OverviewNext]:
    """The soonest thing scheduled on the team. Something already due is due now."""
    found: list[OverviewNext] = []
    if fill_at is not None:
        found.append(OverviewNext(kind="auto_lineup", at=max(fill_at, now), label="Auto-lineup sets the lineup"))
    for p in pickups:
        at = _aware(p.next_attempt_at) or _aware(p.not_before_at)
        if at is None:
            continue
        label = f"Add {p.add_name}" + (f", drop {p.drop_name}" if p.drop_name else "")
        found.append(OverviewNext(kind="pickup", at=max(at, now), label=label))
    for lane in lanes:
        at = _aware(lane.next_decision_at)
        if at is None or lane.status != "active":
            continue
        found.append(OverviewNext(kind="lane", at=max(at, now),
                                  label=f"Stream lane decides on {lane.holder.name}'s spot"))
    if checkin is not None:
        found.append(OverviewNext(kind="checkin", at=max(_aware(checkin.due_at), now),
                                  label=checkins.LABELS.get(checkin.kind, "Check-in")))
    return min(found, key=lambda n: n.at) if found else None


# ------------------------------- what is kept ------------------------------- #


@dataclass(frozen=True)
class _Kept:
    value: Any
    at: float                # monotonic seconds
    epoch: int               # the write epoch it was read in
    ttl: float


class _Keep:
    """A small TTL keep, dropped by any provider write when `fenced` (any process's: core/inflight.py)."""

    def __init__(self, *, fenced: bool):
        self.fenced = fenced
        self._rows: OrderedDict[Any, _Kept] = OrderedDict()

    def get(self, key: Any, *, stale: bool = False) -> Optional[_Kept]:
        kept = self._rows.get(key)
        if kept is None or (self.fenced and kept.epoch != write_epoch()):
            return None
        if not stale and clock.monotonic() - kept.at > kept.ttl:
            return None
        return kept

    def put(self, key: Any, value: Any, ttl: float, epoch: Optional[int] = None) -> None:
        self._rows[key] = _Kept(value, clock.monotonic(), write_epoch() if epoch is None else epoch, ttl)
        self._rows.move_to_end(key)
        while len(self._rows) > MAX_KEPT:
            self._rows.popitem(last=False)

    def clear(self) -> None:
        self._rows.clear()


@dataclass(frozen=True)
class _Season:
    projection: Optional[Mapping[str, Any]]      # None: this league has none (or its read failed)
    as_of: datetime


_overviews = _Keep(fenced=True)
_weeks = _Keep(fenced=True)
_seasons = _Keep(fenced=False)
_building = InFlight("teams_overview")
_projecting: dict[int, asyncio.Task] = {}


def clear() -> None:
    """Drop everything kept (tests)."""
    _overviews.clear()
    _weeks.clear()
    _seasons.clear()
    _projecting.clear()


# ------------------------------- reads ------------------------------- #


@dataclass(frozen=True)
class Account:
    """What every team of the account shares in one overview."""

    user_id: int
    now: datetime
    today: date
    tip_at: Optional[datetime]                   # today's first NBA tip
    prefs: Any                                   # the account's notification preferences
    team_prefs: Mapping[int, Any]                # each team's override
    autopilot: Mapping[int, Any]                 # each team's usr.autopilot row (absent: never switched on)
    dime: bool                                   # CV AI access, and the server's switches on
    calendar: Optional[checkins.Calendar]        # the check-in schedule, when some team has check-ins on


def _owned_teams(user_id: int) -> list[OwnedTeamContext]:
    ids = [t for (t,) in Team.select(Team.team_id).where(Team.user_id == user_id).order_by(Team.team_id).tuples()]
    return [team for team in (ensure_team_owned(t, user_id) for t in ids) if team is not None]


def _first_tip(today: date) -> Optional[time]:
    return Game.get_earliest_game_time_on_date(today)


async def _account(user_id: int, team_ids: list[int], now: datetime) -> Account:
    today = checkins.fantasy_day(now)
    tip = await run_db("teams_overview.first_tip", _first_tip, today)
    prefs, team_prefs = await levels.prefs_of(user_id, team_ids)
    rows = {t: row for t, row in await checkins._autopilot_teams(user_id, team_ids) if row is not None}
    dime = user_id in settings.ai_agent_user_ids and autonomy.acting_available()
    calendar = None
    if dime and any(autonomy.checkins_on(r) for r in rows.values()):
        try:
            calendar = await checkins.calendar(now)
        except Exception as exc:       # without it no check-in is counted on, and none is shown as next
            log.warning("teams_overview_calendar_failed", error=f"{type(exc).__name__}: {exc}")
    return Account(user_id=user_id, now=now, today=today, tip_at=et_at(today, tip) if tip is not None else None,
                   prefs=prefs, team_prefs=team_prefs, autopilot=rows, dime=dime, calendar=calendar)


@dataclass(frozen=True)
class _Plan:
    """What is scheduled on one team, and what its automations wrote today."""

    writes: Sequence[Any] = ()
    pickups: Sequence[Any] = ()
    lanes: Sequence[Any] = ()
    checkin: Any = None


def _team_rows(team_id: int, today: date) -> tuple[list[Any], list[Any]]:
    return _todays_writes(team_id, today), _pending_pickups(team_id)


async def _plan(team: OwnedTeamContext, acct: Account) -> _Plan:
    writes, pickups = await run_db("teams_overview.team_rows", _team_rows, team.team_id, acct.today)
    lanes = (await StreamLaneService.list_for_team(team)).data
    checkin = None
    row = acct.autopilot.get(team.team_id)
    if acct.calendar is not None and autonomy.checkins_on(row):
        days = sorted({s.nba_date for s in acct.calendar.slots()})
        taken = await checkins._taken(team.team_id, days)
        checkin = checkins.next_slot(acct.calendar, row, taken, acct.now)
    return _Plan(writes=writes, pickups=pickups, lanes=list(lanes.open) if lanes else [], checkin=checkin)


async def _no_plan() -> _Plan:
    """Nothing is ever scheduled on the team."""
    return _Plan()


def rules_of(team_id: int, acct: Account, plan: Optional[_Plan], view: Mapping[str, str], *,
             can_write: bool, board_date: Optional[str]) -> Rules:
    """The team's rules today. Without its plan (the read failed) neither the fill nor the swap is
    counted on, since what they wrote today is unknown."""
    prefs, team_pref, row = acct.prefs, acct.team_prefs.get(team_id), acct.autopilot.get(team_id)
    on = automation_settings.of(prefs, team_pref)
    windows = pre_game.windows(on, acct.tip_at) if acct.tip_at is not None else {}
    actions, fill = windows.get(pre_game.DAILY_ACTIONS), windows.get(pre_game.LINEUP)
    writes = list(plan.writes) if plan is not None else []
    fill_ran = any(w.source == "auto" and w.status in COUNTED_AUTO_STATUSES for w in writes)
    fill_failed = not fill_ran and any(w.source == "auto" and w.status in FAILED_STATUSES for w in writes)
    # the late-scratch swap's own count (services/moves/late_scratch_service.py): once a player, and
    # LATE_SCRATCH_SWAPS_PER_DAY a team
    swaps = [w for w in writes if w.source == "availability"]
    counted = [w for w in swaps if w.status in COUNTED_AUTO_STATUSES]
    swapped = {w.trigger_player_id for w in counted if w.trigger_player_id is not None}
    scratch_failed = {w.trigger_player_id for w in swaps
                      if w.status in FAILED_STATUSES and w.trigger_player_id is not None} - swapped
    # the fill's clock is today's; a board on another day (ESPN's own, around 3 AM ET) isn't its
    on_today = board_date == acct.today.isoformat()
    return Rules(
        can_write=can_write,
        late_scratch=view.get(autonomy.LATE_SCRATCH, autonomy.OFF),
        daily_actions=view.get(autonomy.DAILY_ACTIONS, autonomy.OFF),
        actions_due_at=actions.opens if actions is not None and on_today else None,
        fill_applies=on.auto_lineup and plan is not None and on_today,
        fill_ran=fill_ran,
        fill_opens_at=fill.opens if fill is not None else None,
        fill_closes_at=fill.closes if fill is not None else None,
        dime_acts=frozenset(autonomy.acting_rows(row)) if acct.dime else frozenset(),
        next_checkin_at=_aware(plan.checkin.due_at) if plan is not None and plan.checkin is not None else None,
        fill_failed=fill_failed,
        scratch_failed=frozenset(scratch_failed),
        scratch_answered=frozenset(swapped),
        # unread writes count as spent: a swap made, failed or at its limit can't be told apart from none
        scratch_spent=plan is None or len(counted) >= settings.late_scratch_swaps_per_day,
    )


async def _ruled_at(team_id: int, actions: DailyActionsData, rules: Rules) -> dict[int, datetime]:
    """When our verdict last changed on each starter a scratch row benches: NBA id -> the moment.
    Read only where an automation answers rulings; a read that fails leaves none, so nothing is
    counted on to answer one."""
    if rules.late_scratch != autonomy.ACT and autonomy.LATE_SCRATCH not in rules.dime_acts:
        return {}
    ids = sorted({a.counterpart.nba_player_id for a in actions.actions
                  if a.kind == SCRATCH and a.counterpart is not None and a.counterpart.nba_player_id})
    if not ids or not actions.nba_date:
        return {}
    try:
        found = await AvailabilityService.today(ids, date.fromisoformat(actions.nba_date))
    except Exception as exc:
        log.warning("teams_overview_rulings_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return {}
    return {v.nba_player_id: at for v in found if (at := _aware(v.changed_at)) is not None}


def levels_of(team_id: int, acct: Account) -> dict[str, str]:
    """Each automation's level on the team, as the settings show it."""
    row = acct.autopilot.get(team_id)
    view = checkins.team_view(team_id, row, None, acct.prefs, acct.team_prefs.get(team_id))
    return {r["row"]: r["level"] for r in view["rows"]}


def _fill_at(acct: Account, rules: Rules) -> Optional[datetime]:
    """When today's auto-lineup is due on the team; None when it won't run (or already has)."""
    if not rules.fill_applies or rules.fill_ran or not rules.can_write:
        return None
    if rules.fill_failed:      # its retry isn't counted on for the items, so it isn't promised here either
        return None
    if rules.fill_closes_at is None or acct.now >= rules.fill_closes_at:
        return None
    return rules.fill_opens_at


@dataclass(frozen=True)
class _MatchupRead:
    live: Any                                    # LiveMatchupData
    days: Optional[Sequence[Any]]                # the weekly matchup's days; None when they couldn't be built


async def _matchup(team: OwnedTeamContext, league_now: Optional[LeagueNow] = None, version: Optional[int] = None
                   ) -> Optional[_MatchupRead]:
    """One provider read of the matchup, under tonight's box scores and the week's days. None when
    the team has no matchup now (a bye, the offseason). `version` is the one our copy of the league was at
    before the read, which may well be ESPN's own (`league_now` None)."""
    user_id, team_id = team.user_id, team.team_id
    epoch = matchup_hold.reading() if league_now is None else league_now.epoch
    matchup = await MatchupService.get_matchup_by_team_id(user_id, team_id, avg_window="season", league_now=league_now)
    if matchup.status != ApiStatus.SUCCESS or not matchup.data:
        return None
    kept = matchup_hold.keep(user_id, team_id, matchup, epoch, as_of=league_now.checked_at if league_now else None)
    live = await MatchupService.get_live_matchup_by_team_id(user_id, team_id, reuse_from=kept.read_ms)
    if live.status != ApiStatus.SUCCESS or live.data is None:
        return None
    days = None
    if matchup.data.matchup_period != live.data.matchup_period:
        # a write dropped the read just kept and the live score read the provider again, into the
        # next matchup period: the days of the one before aren't this score's
        return _MatchupRead(live=live.data, days=None)
    # kept for the matchup period and the day the week calls today, so ESPN's day turning ends it, and for
    # the version the league is at: the page is told of a new one, whichever of the two this was drawn from
    key = (live.data.matchup_period, matchup_today(matchup.data), league_now.version if league_now else version)
    held = _weeks.get(team_id)
    if held is not None and held.value[0] == key:
        days = held.value[1]
    else:
        try:
            weekly = await MatchupService.weekly_of(team_id, matchup.data)
            if weekly.data is not None:
                days = weekly.data.days
                _weeks.put(team_id, (key, days), WEEK_TTL, epoch)
        except Exception as exc:       # the score still shows; the strip is what's missing
            log.warning("teams_overview_week_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
    return _MatchupRead(live=live.data, days=days)


def _shared_key(team_id: int) -> str:
    return f"teams-overview:season:{team_id}"


def _numbers(value: Any) -> Any:
    """A numpy number as Python's (the simulations' counts), for JSON."""
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(f"{type(value).__name__} is not JSON")


def _shared_form(season: _Season, made: float) -> str:
    """What another process needs of a projection to answer the overview (`season_of`): the
    team's own line, the current matchup's rows and the league's counts, as JSON."""
    p = season.projection
    if p is not None:
        p = {"teams_count": p.get("teams_count"), "playoff_teams": p.get("playoff_teams"),
             "teams": [t for t in p.get("teams") or [] if _field(t, "mine")],
             "matchups": [m for m in p.get("matchups") or [] if _field(m, "status") == "current"]}
    return json.dumps({"made": made, "as_of": season.as_of.isoformat(), "projection": p}, default=_numbers)


async def _share_season(team_id: int, season: _Season) -> None:
    """Hand a projection just made to the other processes, for what is left of SEASON_TTL.
    Never fails the read: a projection that isn't shared is only made again elsewhere."""
    if not shared_state.configured():
        return
    try:
        await shared_state.keep(_shared_key(team_id), _shared_form(season, clock.time()), ttl_s=SEASON_TTL)
    except shared_state.SharedStateUnavailable:
        pass                           # logged by shared_state
    except Exception as exc:
        log.warning("teams_overview_season_not_shared", team_id=team_id, error=f"{type(exc).__name__}: {exc}")


async def _shared_season(team_id: int) -> Optional[tuple[_Season, float]]:
    """The projection another process made for the team while it is fresh: (it, seconds left)."""
    if not shared_state.configured():
        return None
    try:
        raw = await shared_state.read_kept(_shared_key(team_id))
    except shared_state.SharedStateUnavailable:
        return None
    if raw is None:
        return None
    try:
        row = json.loads(raw)
        left = SEASON_TTL - (clock.time() - float(row["made"]))
        season = _Season(row["projection"], datetime.fromisoformat(row["as_of"]))
    except (ValueError, TypeError, KeyError) as exc:
        log.warning("teams_overview_shared_season_unreadable", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return None
    return (season, left) if left > 0 else None


async def _project(team_id: int, league_info: LeagueInfo, league_now: Optional[LeagueNow] = None) -> None:
    now = datetime.now(timezone.utc)
    made: Optional[_Season] = None
    try:
        try:
            made = _Season(await league_projection(league_info, league_now=league_now), datetime.now(timezone.utc))
        except LeagueProjectionUnavailable:
            made = _Season(None, now)
        _seasons.put(team_id, made, SEASON_TTL)
    except Exception as exc:
        log.warning("teams_overview_projection_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        old = _seasons.get(team_id, stale=True)
        # the one it was replacing stands until the retry; with none, the league has none for now.
        # Neither is shared: another process makes its own on its next read
        _seasons.put(team_id, old.value if old is not None else _Season(None, now), SEASON_RETRY)
    finally:
        _projecting.pop(team_id, None)
    if made is not None:
        await _share_season(team_id, made)


async def _season(team: OwnedTeamContext, league_info: LeagueInfo,
                  league_now: Optional[LeagueNow] = None) -> tuple[str, Optional[_Season]]:
    """The league's projection for the team: ("ready", it), ("pending", None) while the first one is
    still being made, ("unavailable", None) for a league that has none. An old one stands in
    while its replacement is made."""
    scoring = team.league.scoring_type if team.league is not None else None
    if league_info.provider != FantasyProvider.ESPN or scoring in ("categories", "roto"):
        return "unavailable", None
    team_id = team.team_id
    fresh = _seasons.get(team_id)
    if fresh is None:
        shared = await _shared_season(team_id)       # made by another process
        if shared is not None:
            _seasons.put(team_id, *shared)
            fresh = _seasons.get(team_id)
    if fresh is None:
        task = _projecting.get(team_id)
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            task = _projecting[team_id] = asyncio.create_task(_project(team_id, league_info, league_now))  # noqa: TID251 Home stops waiting before it is done, and the next look finds it
        await asyncio.wait({task}, timeout=SEASON_BUDGET)
        fresh = _seasons.get(team_id)
    held = fresh or _seasons.get(team_id, stale=True)      # an old one stands in for one still being made
    if held is None:
        return "pending", None
    if held.value.projection is None:
        return "unavailable", None
    return "ready", held.value


# ------------------------------- one team ------------------------------- #


def _error_of(exc: BaseException) -> OverviewError:
    if isinstance(exc, AppError):
        return OverviewError(code=exc.error_code, message=exc.message)
    return OverviewError(code="TEAM_READ_FAILED", message="This team could not be read")


async def _soft(name: str, team_id: int, read: Callable[[], Awaitable[Any]]) -> tuple[Any, bool]:
    """A block's read: (its value, True), or (None, False) when it failed."""
    try:
        return await read(), True
    except Exception as exc:
        log.warning("teams_overview_block_failed", block=name, team_id=team_id,
                    error=f"{type(exc).__name__}: {exc}")
        return None, False


def _names(team: OwnedTeamContext) -> dict[str, Any]:
    """Who the team is, off the stored row: no credentials, so a team that can't be read has its name."""
    try:
        stored = json.loads(team.league_info_json or "{}")
    except ValueError:
        stored = {}
    if not isinstance(stored, dict):       # the column is free text: valid JSON that isn't an object
        stored = {}
    league = team.league
    scoring = (league.scoring_preview or league.scoring_type) if league is not None else stored.get("scoring_preview")
    try:
        provider = FantasyProvider(stored.get("provider") or "espn")
    except ValueError:
        provider = FantasyProvider.ESPN
    stored_league = stored.get("league_name")
    return {
        "sport": sport_of(league).key if league is not None else stored.get("sport") or NBA.key,
        "team_id": team.team_id,
        "team_name": stored.get("team_name") or f"Team {team.team_id}",
        "league_name": (league.name if league is not None and league.name else None)
        or (stored_league if stored_league and stored_league != "N/A" else None),
        "provider": provider,
        "scoring_format": scoring if scoring in ("points", "categories") else None,
    }


async def team_overview(team: OwnedTeamContext, acct: Account, version: Optional[int]) -> TeamOverview:
    """One team's line of the overview, with its league at `version` (None: we keep no copy of it).
    Never raises: a team that can't be read says so itself."""
    team_id, now = team.team_id, acct.now
    try:
        league_info = await load_owned_league_info(team)
    except Exception as exc:
        log.warning("teams_overview_credentials_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        return TeamOverview(**_names(team), state="cant_read", error=_error_of(exc))

    # Automations, pickups, lanes and check-ins are basketball's for now
    automated = facts_of(league_info) is BASKETBALL

    async def board(league_now: Optional[LeagueNow]) -> Any:
        """The day's actions, or the reason the board couldn't be read (the team's `cant_read`)."""
        try:
            return (await DailyActionsService.read(team, league_info, league_now=league_now)).data
        except Exception as exc:
            log.warning("teams_overview_board_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
            return exc

    async def of_the_league() -> tuple[Any, tuple[Any, bool], tuple[Any, bool]]:
        league_now = await league_reader.read(team)
        return await asyncio.gather(
            board(league_now),
            _soft("matchup", team_id, lambda: _matchup(team, league_now, version)),
            _soft("season", team_id, lambda: _season(team, league_info, league_now)),
        )

    (actions, (matchup, matchup_ok), (season, _)), (plan, plan_ok) = await asyncio.gather(
        of_the_league(), _soft("next", team_id, lambda: _plan(team, acct) if automated else _no_plan()))
    missing: list[str] = []

    view, row = None, acct.autopilot.get(team_id)
    try:
        view = levels_of(team_id, acct) if automated else {}
    except Exception as exc:
        log.warning("teams_overview_levels_failed", team_id=team_id, error=f"{type(exc).__name__}: {exc}")
        missing.append("automation")
    automation = None
    if view is not None:
        automation = OverviewAutomation(
            autopilot=autonomy.switch_on(row), dime=acct.dime and autonomy.checkins_on(row),
            lineup=view.get(autonomy.LINEUP, autonomy.OFF),
            daily_actions=view.get(autonomy.DAILY_ACTIONS, autonomy.OFF),
            lanes=view.get(autonomy.LANES, autonomy.OFF),
            late_scratch=view.get(autonomy.LATE_SCRATCH, autonomy.OFF),
        )

    live = matchup.live if matchup is not None else None
    season_state, season_row, win_chance = "unavailable", None, None
    if season is not None:
        season_state, held = season
        if held is not None:
            season_row, win_chance = season_of(held.projection, held.as_of,
                                               live.matchup_period if live is not None else None)
            if season_row is None:
                season_state = "unavailable"
    if win_chance is None and live is not None and automated:
        # no league projection's chance: both rosters' games left priced by the engine (a category
        # league's totals and races too); none when the features service can't price them
        priced = await matchup_whatif.projection(live, league_info, team_id, caller="home", live=True)
        if priced is not None and priced.chance_before is not None:
            win_chance = round(priced.chance_before, 3)

    if not matchup_ok:
        missing.append("matchup")
    unread = actions is None or isinstance(actions, Exception)
    lineup: Optional[LineupState] = None if unread else actions.lineup
    week: Optional[list[OverviewDay]] = [] if matchup_ok else None      # unread with the matchup
    if live is not None:
        if matchup.days is not None:
            week = week_of(matchup.days, live, starting_seats(lineup))
        else:
            week = None
            missing.append("week")
    if not plan_ok:
        missing.append("next")

    out: dict[str, Any] = dict(
        **_names(team), automation=automation,
        matchup=matchup_of(live, win_chance) if live is not None else None, week=week,
        season=season_row, season_state=season_state, missing=missing,
    )
    if live is not None:
        out["scoring_format"] = live.scoring_format

    if unread:
        # the board decides: without it the team's state is unknown, whatever else was read
        error = _error_of(actions) if actions is not None else _error_of(RuntimeError("no board"))
        return TeamOverview(**out, state="cant_read", error=error)
    if lineup is None:
        # a provider whose lineups Court Vision can't read yet: the score, and nothing to judge
        error = OverviewError(code="LINEUP_NOT_SUPPORTED",
                              message=unavailable_message("daily_actions", league_info.provider))
        return TeamOverview(**out, state="cant_read", error=error)

    rules = Rules(can_write=actions.can_write) if not automated else \
        rules_of(team_id, acct, plan, view or {}, can_write=actions.can_write, board_date=actions.nba_date)
    rules = replace(rules, ruled_at=await _ruled_at(team_id, actions, rules))
    items = items_of(actions, rules, now)
    # the live matchup's box scores are one day's: the board's day, unless its baseline lags
    tonights = live is not None and live.game_date == actions.nba_date
    rows, teams = game_states([*live.your_team.roster, *live.opponent_team.roster]) if tonights else ({}, {})
    points_league = (live.scoring_format if live is not None else out["scoring_format"]) != "categories"
    upcoming = None
    if plan is not None:
        upcoming = next_of(now, fill_at=_fill_at(acct, rules), pickups=plan.pickups, lanes=plan.lanes,
                           checkin=plan.checkin)
    runs_itself = acct.dime and autonomy.switch_on(row) and autonomy.checkins_on(row)
    return TeamOverview(
        **out, state=state_of(items, autopilot=runs_itself), items=items,
        tonight=tonight_of(lineup, rows, teams, now, points_league=points_league), next=upcoming,
        nba_date=actions.nba_date, roster_version=actions.roster_version,
        scoring_period_id=actions.scoring_period_id, can_write=actions.can_write,
        write_blocked_reason=actions.write_blocked_reason,
    )


# ------------------------------- every team ------------------------------- #


def attention_of(team: TeamOverview, now: datetime) -> float:
    """How pressing a team is, 0 to 1.25: what the user could do on it, weighed by how much its
    week is still in play. Something only the user will do counts in full (a quarter more with
    its deadline inside SOON), an optional move half, nothing to do nothing; a coin-flip week
    counts in full and a lopsided one down to a quarter (`matchup_odds.closeness`)."""
    if team.state == "needs_you":
        deadlines = [i.deadline_at for i in team.items if i.standing == "needs_you" and i.deadline_at is not None]
        act = NEEDS_SOON if deadlines and min(deadlines) - now <= SOON else 1.0
    elif team.state == "your_call":
        act = YOUR_CALL
    else:
        return 0.0
    chance = team.matchup.win_chance if team.matchup is not None else None
    return round(act * (STAKES_FLOOR + (1 - STAKES_FLOOR) * closeness(chance)), 4)


def order_of(team: TeamOverview, now: datetime) -> tuple[int, float, datetime, int, int]:
    """Most pressing first. Teams with something to do and a week still in play, by
    `attention_of` (then the soonest deadline); a team that can't be read; teams with nothing
    to do, the closest week first; last, the weeks all but settled either way."""
    chance = team.matchup.win_chance if team.matchup is not None else None
    deadlines = [i.deadline_at for i in team.items if i.standing == "needs_you" and i.deadline_at is not None]
    soonest = min(deadlines) if deadlines else _FAR
    tail = (soonest, _STATE_ORDER[team.state], team.team_id)
    if team.state == "cant_read":
        return (1, 0.0, *tail)
    if decided(chance):
        return (3, 0.0, *tail)
    attention = attention_of(team, now)
    if attention > 0:
        return (0, -attention, *tail)
    return (2, -closeness(chance), *tail)


def summarize(teams: list[TeamOverview], now: datetime) -> TeamsOverviewData:
    counts = {s: 0 for s in STATES}
    for t in teams:
        counts[t.state] += 1
    deadlines = [i.deadline_at for t in teams for i in t.items
                 if i.standing == "needs_you" and i.deadline_at is not None]
    return TeamsOverviewData(as_of=now, counts=counts, next_deadline_at=min(deadlines) if deadlines else None,
                             teams=sorted(teams, key=lambda t: order_of(t, now)))


async def _build(user_id: int, now: datetime, leagues: Mapping[int, int]) -> TeamsOverviewData:
    started = clock.perf_counter()         # the account's own reads count toward the build's time
    teams = await run_db("teams_overview.teams", _owned_teams, user_id)
    if not teams:
        return summarize([], now)
    acct = await _account(user_id, [t.team_id for t in teams], now)
    room = asyncio.Semaphore(TEAMS_AT_ONCE)
    took: dict[int, int] = {}

    async def one(team: OwnedTeamContext) -> TeamOverview:
        async with room:
            began = clock.perf_counter()
            try:
                version = leagues.get(team.league_id) if team.league_id is not None else None
                return await team_overview(team, acct, version)
            except Exception as exc:       # nothing above should raise; if it does, it is this team's alone
                log.exception("teams_overview_team_failed", team_id=team.team_id)
                return TeamOverview(**_names(team), state="cant_read", error=_error_of(exc))
            finally:
                took[team.team_id] = round((clock.perf_counter() - began) * 1000)

    data = summarize(list(await asyncio.gather(*(one(t) for t in teams))), now)
    log.info("teams_overview_built", user_id=user_id, teams=len(teams), counts=data.counts,
             elapsed_ms=round((clock.perf_counter() - started) * 1000), team_ms=took)
    return data


async def overview(user_id: int, now: Optional[datetime] = None) -> TeamsOverviewData:
    """Every team of the account, each with its state. Kept OVERVIEW_TTL, and never across a
    provider write (the fence reaches every process: core/inflight.py) or a change of one of its leagues."""
    leagues = await league_reader.versions(user_id)
    kept = _overviews.get(user_id)
    if kept is not None and kept.value[0] == leagues:
        return kept.value[1]

    async def build(_seal: Any) -> TeamsOverviewData:
        epoch = write_epoch()
        data = await _build(user_id, now or datetime.now(timezone.utc), leagues)
        _overviews.put(user_id, (leagues, data), OVERVIEW_TTL, epoch)
        return data

    return await _building.run((user_id, write_epoch(), *sorted(leagues.items())), build)
