"""
The Week desk, worked out on the features service ("Facts in Python, processing in Rust"; the
browser-math plan's steps 2 to 4). The browser holds what the user has chosen and draws the answer;
nothing about lineups, drops, adds or the score is worked out there or here.

    POST /teams/{team_id}/desk          -> desk(team, ask)      a press and everything the desk draws after it
    POST /teams/{team_id}/desk/market   -> market(team, ask)    the free agents weighed against that week
    GET  /terminal/{team_id}/macros/{name} -> terminal_macro(team, name, ...)    who a terminal macro names
    POST   /terminal/{team_id}/plans                -> terminal_plan(team, ask)        what a terminal write would do
    POST   /terminal/{team_id}/plans/{plan_id}/send -> terminal_send(team, plan_id)    that write, made
    DELETE /terminal/{team_id}/plans/{plan_id}      -> terminal_forget(team, plan_id)  a plan let go of unsent
    GET  /terminal/{team_id}/{read}     -> terminal_read(team, ask, ...)    what the terminal reads of the week

What goes with each ask (`typestry.features.DeskFacts`, beside the week's own facts):

- **The week** (services/desks/team_week.py, from our own copy of the league while it is as ESPN has it now),
  kept between presses (services/desks/week_hold.py). The ask says
  how much of it to read again (`Read`): nothing for a press; tonight's box scores when a line of a
  rostered player's is pushed or the live timer comes round; ESPN's board for today too on the
  lineup timer; everything on opening the desk, coming back to the tab and after a send. Each reads
  what the one before it does. A timer's read that fails leaves the week it had, with the time it
  was read, and the desk's status line says how old that is. A finished week (`period`) is its
  stored lineups, and nothing on it moves. A later week (`period` too) is read whole by every ask but
  a press: it has no today, so its lineups can be set and nothing else on it is live.
- **What changes without ESPN**, read on every ask: the open stream lanes, the pickups still to be
  made, the players the user protected.
- **The free agents the ask names**, as the searches gave them to the browser, with their teams'
  games over the week for who they play.
- **A category league's categories**, with the makes and attempts of each rate.
- **Today's moves on screen**, as the browser was given them: staging one is the service's to do.

The terminal's macros (`@fa:5`, `@worst`, `@out`, `@idle`, `@bench`, `@opp`; the terminal's step 2b)
are answered on the same week with nothing staged: the terminal sends what it changes straight to
ESPN, never to the tray. Each reads today's lineup and tonight's box scores again (`Read` "lineup"),
and never names anyone on a lineup held from before: a board ESPN won't give now is the macro's
`error`. `@fa` weighs the market's own search. The terminal's other reads (`matchup`, `fa`, `roster`,
`games`, `pickups`) are on that week too; services/desks/terminal_reads.py is each command's own.

So are its writes (`swap`, `start`, `bench`, `drop`, `add`, `ir`, `auto`, `cancel`). The service
plans one (what it moves, what it does to the week) with the write that makes it; the plan is kept
for its send (PLAN_TTL_S, in Redis so any process can send it) and printed above `Send to ESPN? [y/N]`. The y
plans the same op again on a fresh read and makes the fresh write through the desk's own write
paths (the lineup editor, the roster transaction, the scheduled pickup), with every check they
make, only when it is still the write the user saw: a lineup that moved in between sends nothing.

Autoslot's plan for today is the lineup editor's own fill (`LineupEditorService.plan_today`), which
knows ESPN's locks and Dime's pins; the service plans the other days. When ESPN's board isn't the one
the kept week has, the week is read again first, so the plan lands on the lineup it was made for.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from typing import Any, Callable, Collection, Literal, Mapping, Optional, Sequence, Union, cast

from typestry import Route, features

from pydantic import TypeAdapter

from services.leagues.owned_teams import OwnedTeamContext, load_owned_league_info
from core import shared_state
from cv_core.errors import AppError, BadRequestError, NotFoundError, ServiceUnavailableError
from cv_core.db.league_copy import FREE_AGENTS
from cv_core.logging import get_logger
from cv_core.nba_calendar import EASTERN
from db.base import run_db
from schemas.common import ApiStatus, BaseResponse, LeagueInfo
from schemas.lineup_editor import ApplyLineupMovesReq, LineupDayReq, LineupSlotReq, SendLineupsReq
from schemas.roster_transaction import RosterTransactionReq
from schemas.scheduled_pickup import ScheduledPickup, SchedulePickupReq
from schemas.stream_lane import StreamLane
from schemas.streamer import StreamerMode, StreamerPlayerResp
from schemas.team_week import (
    KeptLockPlan,
    KeptWritePlan,
    LockPlan,
    LockedPlayer,
    MacroName,
    PlanWrite,
    TerminalMacroResp,
    TerminalPlanData,
    TerminalPlanReq,
    TerminalPlanResp,
    TerminalSent,
    TerminalSentResp,
    WriteCancel,
    WriteLineup,
    WriteLineups,
    WriteSchedule,
    WriteTransact,
)
from schemas.week_desk import (
    ActAutoslot,
    Read,
    WeekDeskBase,
    WeekDeskData,
    WeekDeskMarketData,
    WeekDeskMarketReq,
    WeekDeskMarketResp,
    WeekDeskReq,
    WeekDeskResp,
)
from services.numbers import fantasy_client
from services.leagues import league_reader
from services.moves import roster_protection
from services.desks import team_week, week_hold
from services.dime import proposals
from services.numbers.fantasy_client import dumped
from services.moves.lineup_editor_service import LineupEditorService, RosterMoveInvalid, RosterStale
from services.desks.matchup_service import MatchupService
from services.desks.past_week_service import NOT_FINISHED, NOT_STORED, PastWeekService
from services.moves.next_day import day_label
from services.moves.roster_protection import RosterProtectionService
from services.moves.roster_transaction_service import RosterTransactionService
from services.moves.scheduled_pickup_service import ScheduledPickupService
from services.scoring.resolver import resolve_scoring
from services.sports import SportFacts, facts_for, facts_of
from services.moves.stream_lane_service import StreamLaneService
from services.numbers.streamer_service import StreamerService
from services.desks.upcoming_week_service import UpcomingWeekService
from cv_core.espn_vocab import POSITION_MAP

log = get_logger("week_desk")

WEEK = "week"
# The market's free agents: the service weighs the best 150 of a list, and our copy of the league keeps as many.
POOL_SIZE = FREE_AGENTS
POOL_TTL_S = 5 * 60.0
# The desk's timers read tonight's scores and today's lineup again. The later days and the stored
# scores come only with the whole week, so a timer reads it all once it was last read this long ago.
WHOLE_FOR_S = 15 * 60.0
# All the desk reads beside a finished week: nothing on it moves.
FINISHED: features.DeskFacts = {"finished": True}


@dataclass(frozen=True)
class Week:
    """One read of a team's week, as it is kept."""
    body: dict[str, Any]                         # `services.desks.team_week.Facts.body`
    read_at: int                                 # epoch ms
    history: list[features.ScoreSnapshot]        # the matchup's stored scores, one a morning
    boards_id: str
    whole_at: int = 0                            # epoch ms: when all of it was read, not only a part


@dataclass(frozen=True)
class NoWeek:
    """Why the team has no week now (a bye, the offseason)."""
    status: ApiStatus
    message: str


def _now_ms() -> int:
    return int(time.time() * 1000)


def _digest(value: Any) -> str:
    return hashlib.sha1(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()[:16]


def boards_id(boards: Optional[Sequence[Optional[Mapping[str, Any]]]]) -> str:
    """What the browser compares its boards by: the same while nothing on one but the time it was
    read has moved."""
    return _digest([b and {k: v for k, v in b.items() if k != "fetched_at"} for b in boards or ()])


# ------------------------------- the week ------------------------------- #


async def _history(team: OwnedTeamContext, week: Mapping[str, Any]) -> list[features.ScoreSnapshot]:
    """The matchup's stored scores, for the race; none before it has a day played, or when they
    can't be read."""
    if not any(d["day_type"] == "past" for d in week["days"]):
        return []
    try:
        found = await MatchupService.get_score_history(team.team_id, week["matchup_period"])
    except NotFoundError:
        return []
    except Exception as exc:
        log.warning("week_desk_history_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return []
    points = [dumped(p) for p in (found.data.history if found.data else [])]
    for p in points:
        for side in ("your_categories", "opponent_categories"):
            # a rate with no attempts yet has no figure
            p[side] = p[side] and {k: v for k, v in p[side].items() if v is not None}
    return points


async def _again(team: OwnedTeamContext, body: dict[str, Any], read: Read,
                 strict: bool = False) -> tuple[Optional[dict[str, Any]], bool]:
    """The kept facts with the parts `read` names read again, and whether they were. No facts: the
    whole week has to be read. `strict`: today's board must be read now (`team_week.with_today`)."""
    if read == "lineup":
        with_today = await team_week.with_today(team, body, strict=strict)
        if with_today is None:
            return None, False
        body = with_today
    try:
        return await team_week.with_live(team, body), True
    except Exception as exc:
        log.warning("week_desk_live_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return body, False


async def _week(team: OwnedTeamContext, read: Read, *, strict: bool = False) -> Union[Week, NoWeek]:
    """The team's week, read again as far as `read` says. Raises the provider's errors when the
    whole week has to be read and can't be, unless a timer asked: it gets the week that was kept, as
    old as it is. `strict` (the terminal's asks) never falls back on a kept read: today's board that
    can't be read now raises `team_week.LineupUnread`, whether the week under it is a kept one or
    was read whole, and so does a whole week that can't be."""
    mark = await league_reader.mark(team.team_id)
    kept = None if read == "all" else await week_hold.take(team.user_id, team.team_id, WEEK, mark)
    week = Week(**kept) if kept is not None else None
    if week is not None and read == "kept":
        return week
    if week is not None and _now_ms() - week.whole_at < WHOLE_FOR_S * 1000:
        body, fresh = await _again(team, week.body, read, strict)
        if body is not None:
            week = replace(week, body=body, read_at=_now_ms() if fresh else week.read_at,
                           boards_id=boards_id(body["boards"]))
            await week_hold.keep(team.user_id, team.team_id, WEEK, asdict(week), mark)
            return week
    try:
        facts = await team_week.read_facts(team)
    except Exception as exc:
        if week is None:
            raise
        if strict:
            raise team_week.LineupUnread() from exc
        log.warning("week_desk_whole_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return week
    if facts.body is None:
        return NoWeek(facts.status, facts.message)
    if strict and facts.unread:
        raise team_week.LineupUnread()
    now = _now_ms()
    week = Week(body=facts.body, read_at=now, history=await _history(team, facts.body["week"]),
                boards_id=boards_id(facts.body["boards"]), whole_at=now)
    await week_hold.keep(team.user_id, team.team_id, WEEK, asdict(week), mark)
    return week


async def _finished(team: OwnedTeamContext, period: int) -> Union[Week, NoWeek]:
    """A finished week, from its stored lineups."""
    mark = await league_reader.mark(team.team_id)
    what = f"past:{period}"
    kept = await week_hold.take(team.user_id, team.team_id, what, mark)
    if kept is not None:
        return Week(**kept)
    found = await PastWeekService.week(team, period)
    if found.status != ApiStatus.SUCCESS or found.data is None or not found.data.days:
        return NoWeek(found.status, found.message)
    # with no board to say it, the sport is said here
    body = {"sport": found.data.sport, "week": dumped(found.data), "live": None, "matchup": None, "boards": None,
            "today_day": None, "verdicts": []}
    week = Week(body=body, read_at=_now_ms(), history=[], boards_id=boards_id(None))
    await week_hold.keep(team.user_id, team.team_id, what, asdict(week), mark)
    return week


async def _ahead(team: OwnedTeamContext, period: int, read: Read) -> Union[Week, NoWeek]:
    """A later week of the season: kept between presses, and read whole whenever it is read again."""
    mark = await league_reader.mark(team.team_id)
    what = f"ahead:{period}"
    kept = await week_hold.take(team.user_id, team.team_id, what, mark) if read == "kept" else None
    if kept is not None:
        return Week(**kept)
    facts = await team_week.read_ahead(team, period)
    if facts.body is None:
        return NoWeek(facts.status, facts.message)
    now = _now_ms()
    week = Week(body=facts.body, read_at=now, history=[], boards_id=boards_id(facts.body["boards"]), whole_at=now)
    await week_hold.keep(team.user_id, team.team_id, what, asdict(week), mark)
    return week


async def _other(team: OwnedTeamContext, period: int, read: Read) -> tuple[Union[Week, NoWeek], bool]:
    """Another week than the one under way, and whether it is a later one. The dates say which, by the
    league's settings as we stored them, and ESPN has the last word: a week whose first day has come is
    still a later one until ESPN turns to it, and so is one the stored settings have the dates of wrong."""
    if UpcomingWeekService.is_ahead(team, period):
        return await _ahead(team, period, read), True
    try:
        return await _finished(team, period), False
    except AppError as unread:
        if unread.error_code not in (NOT_STORED, NOT_FINISHED):
            raise
        try:
            return await _ahead(team, period, read), True
        except AppError as exc:
            raise (unread if exc.error_code == "WEEK_NOT_AHEAD" else exc) from None


def _board_today(week: Week) -> Optional[dict[str, Any]]:
    today = week.body["today_day"]
    return week.body["boards"][today] if today is not None else None


def dates_of(week: Week) -> list[date]:
    days = sorted(week.body["week"]["days"], key=lambda d: d["day_index"])
    return [date.fromisoformat(d["date"]) for d in days]


def facts_of_week(week: Week) -> SportFacts:
    """What the week's sport answers."""
    return facts_for(week.body["week"].get("sport"))


def _periods(week: Week) -> list[Optional[int]]:
    """ESPN's number for each day, counted from a board that knows its own."""
    dates, facts = dates_of(week), facts_of_week(week)
    for board in week.body["boards"] or ():
        if board and board["scoring_period_id"] is not None and board["nba_date"]:
            at = date.fromisoformat(board["nba_date"])
            return [board["scoring_period_id"] + facts.steps(at, d) for d in dates]
    return [None] * len(dates)


def _playing(week: Week) -> bool:
    live = week.body["live"]
    if live is None:
        return False
    rows = [*live["your_team"]["roster"], *live["opponent_team"]["roster"]]
    return any((p.get("live") or {}).get("game_status") == 2 for p in rows)


# ------------------------------- the desk's own facts ------------------------------- #


def _games(facts: SportFacts, teams: Sequence[str], days: Sequence[date]) -> dict[str, list[features.TeamGame]]:
    """Each team's games of these lineup days: who they play, and whether it has started."""
    out: dict[str, list[features.TeamGame]] = {t: [] for t in teams}
    for day, g in facts.team_games([t.upper() for t in teams], days):
        for t in teams:
            if t.upper() in (g.home_team_id, g.away_team_id):
                home = g.home_team_id == t.upper()
                out[t].append({"date": day.isoformat(), "home": home, "status": g.status,
                               "opponent": g.away_team_id if home else g.home_team_id})
    return out


def desk_facts(week: Week, ask: WeekDeskBase, *, now: datetime, lanes: Sequence[StreamLane],
               pickups: Sequence[ScheduledPickup], protected: Collection[int],
               schedules: dict[str, list[features.TeamGame]]) -> features.DeskFacts:
    """What the desk reads beside the week, as the service takes it."""
    board = _board_today(week)
    return {
        "now": now.astimezone(EASTERN).replace(tzinfo=None).isoformat(timespec="seconds"),
        "free_agents": [dumped(f) for f in ask.free_agents],
        "schedules": schedules,
        "lanes": [dumped(lane) for lane in lanes],
        "pickups": [{"id": p.id, "lane": p.lane_id is not None, "add": {"id": p.add.player_id, "name": p.add.name},
                     "drop": p.drop.player_id if p.drop else None, "date": p.nba_date.isoformat()} for p in pickups],
        "protected": sorted(protected),
        "adds": board["acquisitions"] if board else None,
        "history": week.history,
    }


def ahead_facts(*, now: datetime, protected: Collection[int]) -> features.DeskFacts:
    """What the desk reads beside a later week. Adds, drops, lanes and pickups are all made from
    today on, in the week under way, so none of them are here."""
    return {"now": now.astimezone(EASTERN).replace(tzinfo=None).isoformat(timespec="seconds"),
            "protected": sorted(protected)}


def scoring_facts(team: OwnedTeamContext) -> features.DeskFacts:
    """What of the league's scoring the service prices with: a category league's categories, each rate with its makes
    and attempts, from which it works out what each day and the week come to stat by stat; and, in a sport whose
    players take turns, a points league's weights, for what each day holds for each player. Nothing for the others:
    their boards say what a game of a player's is worth."""
    scoring = resolve_scoring(team.league)
    if scoring.is_categories:
        return {"categories": fantasy_client.categories_of(scoring)}
    if not scoring.sport.player_kinds:
        return {}
    paid = fantasy_client.scoring_body(scoring)
    return {"weights": paid["weights"], "position_weights": paid.get("position_weights") or {}}


async def _facts(team: OwnedTeamContext, week: Week, ask: WeekDeskBase,
                 pool: Sequence[Mapping[str, Any]] = ()) -> features.DeskFacts:
    """`pool`: the market's free agents, whose schedules are read with those of the ones named."""
    dates = dates_of(week)
    teams = sorted({t for t in [*(f.team for f in ask.free_agents), *(f["team"] for f in pool)] if t})

    async def games() -> dict[str, list[features.TeamGame]]:
        return await run_db("week_desk.games", _games, facts_of_week(week), teams, dates) if teams else {}

    lanes, pickups, protected, schedules = await asyncio.gather(
        StreamLaneService.list_for_team(team), ScheduledPickupService.list_for_team(team),
        roster_protection.ids(team.team_id), games())
    return desk_facts(week, ask, now=datetime.now(EASTERN), lanes=lanes.data.open if lanes.data else [],
                      pickups=pickups.data.pending if pickups.data else [],
                      protected=protected, schedules=schedules)


# ------------------------------- the asks ------------------------------- #


async def _answer[Takes, Answers](route: Route[Takes, Answers], body: Takes, context: Mapping[str, Any],
                                  check: Optional[Callable[[Answers], None]] = None) -> Answers:
    """The service's answer; one that `check` refuses is no answer. Its refusal of the ask (422
    WEEK_BAD_ASK, a day the week doesn't have) is the caller's 400; a service that can't answer is
    503 WEEK_UNAVAILABLE."""
    try:
        return await asyncio.to_thread(fantasy_client.answer, route, body, dict(context), check=check)
    except ServiceUnavailableError:
        raise ServiceUnavailableError(team_week.UNAVAILABLE, "The week couldn't be worked out just now. "
                                                             "Try again in a minute.") from None


def _drawn[Answer: (features.DeskView, features.PoolAnswer, features.MacroAnswer, features.TerminalRead)](answer: Answer) -> Answer:
    """The answer as the browser or the terminal gets it: all of it but how long the service took, which
    would make a new answer of one that says the same (`HandedOn("ms")`)."""
    return cast(Answer, {k: v for k, v in answer.items() if k != "ms"})


async def draw(week: Week, facts: features.DeskFacts, ask: WeekDeskReq, act: Optional[features.DeskAct],
               context: Mapping[str, Any], plan_error: Optional[str] = None) -> WeekDeskData:
    """Everything the desk draws after `act`, on a week as it was read and the desk's own facts."""
    answer = await _answer(features.WEEK_DESK, {
        "week": team_week.facts_in(week.body), "desk": {**facts, "moves": [dumped(r) for r in ask.rows]}, "act": act,
        "choices": dumped(ask.choices, by_alias=True), "look": dumped(ask.look, by_alias=True),
    }, context)
    live = week.body["live"]
    return WeekDeskData(
        desk=_drawn(answer), period=week.body["week"]["matchup_period"], boards_id=week.boards_id,
        boards=None if ask.boards == week.boards_id else week.body["boards"] or [],
        today_day=week.body["today_day"], periods=_periods(week), read_at=week.read_at,
        live_age_ms=live and live["live_age_ms"], playing=_playing(week), plan_error=plan_error)


def act_of(ask: WeekDeskReq, today: Optional[list[tuple[int, int]]] = None) -> Optional[features.DeskAct]:
    """The press as the service reads it; `today` is the lineup editor's fill for one that plans today."""
    if isinstance(ask.act, ActAutoslot):
        return {"do": "autoslot", "days": ask.act.days, "today": today}
    return dumped(ask.act, by_alias=True)


def plans_today(ask: WeekDeskReq, week: Week) -> bool:
    """Whether the press asks for today's lineup, which the lineup editor plans."""
    return isinstance(ask.act, ActAutoslot) and week.body["today_day"] in ask.act.days \
        and _board_today(week) is not None


async def _today_plan(team: OwnedTeamContext, week: Week
                      ) -> tuple[Union[Week, NoWeek], Optional[list[tuple[int, int]]], Optional[str]]:
    """Today's lineup filled by the lineup editor, (player id, slot id) each, on the week it was made
    for; or why it couldn't be."""
    try:
        found = await LineupEditorService.plan_today(team, await load_owned_league_info(team),
                                                     league_now=await league_reader.read(team))
    except AppError as exc:
        return week, None, exc.message
    plan = found.data
    if plan is None:
        return week, None, found.message
    read: Union[Week, NoWeek] = week
    held = _board_today(week)
    if held is None or plan.roster_version != held["roster_version"]:
        read = await _week(team, "all")
        board = _board_today(read) if isinstance(read, Week) else None
        if board is None or board["roster_version"] != plan.roster_version:
            return read, None, "Your lineup changed on ESPN while it was being planned: try again."
    return read, [(m.player_id, m.to_slot_id) for m in plan.moves], None


async def desk(team: OwnedTeamContext, ask: WeekDeskReq) -> WeekDeskResp:
    """The desk after a press: the choices it leaves and everything to draw. An ask that names a day
    the week doesn't have is refused 400 WEEK_BAD_ASK; a team with no matchup now has no data."""
    period, ahead = ask.period, False
    if period is None:
        week = await _week(team, ask.read)
    else:
        week, ahead = await _other(team, period, ask.read)
    today, plan_error = None, None
    if isinstance(week, Week) and plans_today(ask, week):
        week, today, plan_error = await _today_plan(team, week)
    if isinstance(week, NoWeek):
        return WeekDeskResp(status=week.status, message=week.message, data=None)
    if period is not None and not ahead:
        facts = FINISHED
    else:
        facts = (ahead_facts(now=datetime.now(EASTERN), protected=await roster_protection.ids(team.team_id)) if ahead
                 else await _facts(team, week, ask))
        facts.update(scoring_facts(team))
    return WeekDeskResp(status=ApiStatus.SUCCESS, message="Week fetched",
                        data=await draw(week, facts, ask, act_of(ask, today), {"team_id": team.team_id}, plan_error))


async def _pool(team: OwnedTeamContext, day: Optional[int]) -> dict[str, Any]:
    """The free agents a market lists: the week's, or a day's. Kept for POOL_TTL_S, as the search
    prices every one of them, and only for the mark the league is at: a player somebody has taken since
    is on no list."""
    league_info = await load_owned_league_info(team)
    if facts_of(league_info).sport.lineup_period == "week":
        day = None                  # his week is his day: one list, whichever is asked for
    mark = await league_reader.mark(team.team_id)
    what = f"pool:{'week' if day is None else day}"
    kept = await week_hold.take(team.user_id, team.team_id, what, mark)
    if kept is not None:
        return kept
    found = await StreamerService.find_streamers(
        league_info=league_info, fa_count=POOL_SIZE, exclude_injured=True,
        mode=StreamerMode.WEEK if day is None else StreamerMode.DAILY, target_day=day, team_id=team.team_id,
        league_now=await league_reader.read(team))
    rows = [dumped(f) for f in (found.data.streamers if found.data else [])]
    pool = pool_of(rows)
    if found.status == ApiStatus.SUCCESS:
        await week_hold.keep(team.user_id, team.team_id, what, pool, mark, ttl_s=POOL_TTL_S)
    return pool


def _market_ask(ask: WeekDeskMarketReq) -> features.PoolAsk:
    """The ask as the service reads it. The request's own model has seen that each names its day or
    its player."""
    if ask.ask == "day" and ask.day is not None:
        return {"ask": "day", "day": ask.day}
    if ask.ask == "drops" and ask.player is not None:
        return {"ask": "drops", "player": ask.player, "day": ask.day, "from": ask.from_}
    if ask.ask == "replace" and ask.player is not None:
        return {"ask": "replace", "player": ask.player, "from": ask.from_}
    return {"ask": "week"}


def pool_of(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Free agents as a market lists them, with what the browser compares them by."""
    return {"id": _digest(rows), "rows": rows}


def in_week(week: Week, pool: dict[str, Any]) -> dict[str, Any]:
    """`pool` with its days counted from the matchup's first. A list counts them from the calendar's week, which is the
    matchup's own but in a football playoff round, where it is one of the round's two."""
    facts, dates = facts_of_week(week), dates_of(week)
    if facts.sport.lineup_period != "week" or not dates:
        return pool
    ahead = facts.steps(dates[0], facts.today())
    if ahead <= 0:
        return pool
    return pool_of([{**row, "game_days": [d + ahead for d in row["game_days"]]} for row in pool["rows"]])


async def weigh(week: Week, facts: features.DeskFacts, pool: Mapping[str, Any], ask: WeekDeskMarketReq,
                context: Mapping[str, Any]) -> WeekDeskMarketData:
    """`pool` (`pool_of`) weighed against a week as it was read, with what the user has staged on it."""
    rows = pool["rows"]
    if ask.ask == "drops":
        # one player against the roster: he may have come from today's moves rather than a list
        listed = {r["player_id"] for r in rows}
        rows = rows + [dumped(f) for f in ask.free_agents if f.player_id not in listed]
    answer = await _answer(features.WEEK_DESK_MARKET, {
        "week": team_week.facts_in(week.body), "desk": facts, "pool": rows, "ask": _market_ask(ask),
        "choices": dumped(ask.choices, by_alias=True),
    }, context)
    return WeekDeskMarketData(market=_drawn(answer), pool_id=pool["id"],
                              pool=None if ask.pool == pool["id"] else [StreamerPlayerResp(**r) for r in pool["rows"]])


@dataclass(frozen=True)
class WithPool:
    """A team's week with the free agents it can be weighed against: what `draw` and `weigh` take."""
    week: Week
    facts: features.DeskFacts
    pool: dict[str, Any]
    pool_error: Optional[Exception] = None       # why `pool` is empty, when they couldn't be read


async def with_pool(team: OwnedTeamContext, read: Read, ask: Optional[WeekDeskBase] = None,
                    day: Optional[int] = None, *, need_pool: bool = True) -> Union[WithPool, NoWeek]:
    """The week, read again as far as `read` says, and the free agents a market lists for it (or for
    `day`). Free agents that can't be read raise, unless they aren't needed: `pool_error` has why."""
    async def listed() -> tuple[dict[str, Any], Optional[Exception]]:
        try:
            return await _pool(team, day), None
        except Exception as exc:
            if need_pool:
                raise
            return pool_of([]), exc
    week, (pool, pool_error) = await asyncio.gather(_week(team, read), listed())
    if isinstance(week, NoWeek):
        return week
    pool = in_week(week, pool)
    return WithPool(week, await _facts(team, week, ask or WeekDeskBase(), pool["rows"]), pool, pool_error)


async def finished_before(team: OwnedTeamContext, week: Week) -> Union[Week, NoWeek]:
    """The matchup before this one, from its stored lineups."""
    return await _finished(team, week.body["week"]["matchup_period"] - 1)


async def market(team: OwnedTeamContext, ask: WeekDeskMarketReq) -> WeekDeskMarketResp:
    """The free agents weighed against the week as the user has it staged."""
    found = await with_pool(team, "kept", ask, ask.day)
    if isinstance(found, NoWeek):
        return WeekDeskMarketResp(status=found.status, message=found.message, data=None)
    if resolve_scoring(team.league).sport.player_kinds:     # he is worth on each day what the desk says
        found.facts.update(scoring_facts(team))
    return WeekDeskMarketResp(status=ApiStatus.SUCCESS, message=f"{len(found.pool['rows'])} free agents",
                              data=await weigh(found.week, found.facts, found.pool, ask, {"team_id": team.team_id}))


# ------------------------------- the terminal's macros ------------------------------- #


# What a macro answers when today's board can't be read from ESPN now: it names nobody on a lineup
# held from before.
LINEUP_UNREAD = "today's lineup can't be read from ESPN just now: try again in a minute"


def _check_macro(answer: features.MacroAnswer) -> None:
    """ValueError on an answer that neither names anyone nor says why, which the contract lets through."""
    if answer.get("picks") is None and answer.get("error") is None:
        raise ValueError("an answer with neither picks nor an error")


async def terminal_macro(team: OwnedTeamContext, name: MacroName, *, day: Optional[int] = None,
                         n: Optional[int] = None, tz: Optional[str] = None) -> TerminalMacroResp:
    """Who one of the terminal's macros names on the team's week as ESPN holds it, each with a note,
    or why it names nobody. `day` is the prompt's day (none: today), `n` how many `@fa` names (10),
    `tz` the zone tip times are in (ET). A time zone that isn't one is a 400 TZ_INVALID, a day the week
    doesn't have a 400 WEEK_BAD_ASK; a team with no matchup now answers with no data."""
    team_week.check_tz(tz)
    reads = [_week(team, "lineup", strict=True), *([_pool(team, None)] if name == "fa" else [])]
    week, *pool = await asyncio.gather(*reads, return_exceptions=True)
    if isinstance(week, team_week.LineupUnread):
        return TerminalMacroResp(status=ApiStatus.SUCCESS, message=f"@{name}",
                                 data=_drawn(features.MacroAnswer(error=LINEUP_UNREAD, ms=0)))
    if isinstance(week, BaseException):
        raise week
    if isinstance(week, NoWeek):                    # a bye: no matchup, whatever the search said
        return TerminalMacroResp(status=week.status, message=week.message, data=None)
    searched = pool[0] if pool else {"rows": []}
    if isinstance(searched, BaseException):
        raise searched
    rows = searched["rows"]
    facts = await _facts(team, week, WeekDeskBase(), rows)
    answer = await _answer(features.TERMINAL_MACRO, {
        "week": team_week.facts_in(week.body), "desk": facts, "pool": rows, "ask": {"name": name, "n": n, "day": day, "tz": tz},
    }, {"team_id": team.team_id}, _check_macro)
    return TerminalMacroResp(status=ApiStatus.SUCCESS, message=f"@{name}", data=_drawn(answer))


# ------------------------------- the terminal's writes ------------------------------- #


PLAN_REFUSED = "TERMINAL_PLAN_REFUSED"
PLAN_GONE = "TERMINAL_PLAN_GONE"
PLAN_UNAVAILABLE = "TERMINAL_PLAN_UNAVAILABLE"
GONE = "that plan is gone: run the command again"
# Long enough to read a plan and answer y/N; a plan left longer is planned again.
PLAN_TTL_S = 15 * 60.0
# Without Redis: the plans of the last few prompts.
MAX_OWN_PLANS = 256
# The ids a plan is named by: whole numbers the shell's JSON carries exactly.
PLAN_IDS = 2 ** 53

WRITE: TypeAdapter[PlanWrite] = TypeAdapter(PlanWrite)

_own_plans: OrderedDict[str, tuple[float, str]] = OrderedDict()


def _plan_name(team_id: int, plan_id: int) -> str:
    return f"terminal_plan:{team_id}:{plan_id}"


async def _keep_plan(name: str, kept: dict[str, Any]) -> None:
    """Keep a plan for its send. A Redis that can't keep it now is a 503: the send would find nothing."""
    text = json.dumps(kept, separators=(",", ":"))
    if not shared_state.configured():
        _own_plans[name] = (time.monotonic() + PLAN_TTL_S, text)
        _own_plans.move_to_end(name)
        while len(_own_plans) > MAX_OWN_PLANS:
            _own_plans.popitem(last=False)
        return
    try:
        await shared_state.keep(name, text, ttl_s=PLAN_TTL_S)
    except shared_state.SharedStateUnavailable:
        raise ServiceUnavailableError(PLAN_UNAVAILABLE, "The plan couldn't be kept for its send just now. "
                                                        "Run it again in a minute.") from None


async def _read_plan(team: OwnedTeamContext, name: str) -> Optional[dict[str, Any]]:
    """The plan kept as `name`, when it is this user's for this team; None when it is gone (never
    made, expired, sent, forgotten) or someone else's. Raises SharedStateUnavailable."""
    if shared_state.configured():
        text = await shared_state.read_kept(name)
    else:
        until, text = _own_plans.get(name, (0.0, None))
        if time.monotonic() >= until:
            _own_plans.pop(name, None)
            text = None
    if text is None:
        return None
    kept = json.loads(text)
    if kept["user_id"] != team.user_id or kept["team_id"] != team.team_id:
        return None
    return kept


async def _forget_plan(name: str) -> bool:
    """Let go of a kept plan: whether it was there. Raises SharedStateUnavailable."""
    if shared_state.configured():
        return await shared_state.forget(name)
    return _own_plans.pop(name, None) is not None


def clear_plans() -> None:
    """Drop every plan this process keeps (tests)."""
    _own_plans.clear()


@dataclass(frozen=True)
class Planned:
    """What the service made of a write on the week as it was read: the plan the shell prints and
    the write that makes it."""
    plan: features.WritePlan
    write: PlanWrite


def _check_plan(answer: features.WritePlanAnswer) -> None:
    """ValueError on an answer that neither plans the write nor says why it can't be made, which the
    contract lets through, and on a write the desk's own write paths wouldn't take."""
    if answer.get("error") is not None:
        return
    if answer.get("plan") is None:
        raise ValueError("an answer with neither a plan nor an error")
    WRITE.validate_python(answer.get("write"))


async def _planned(team: OwnedTeamContext, team_name: str, op: features.WriteOp, day: Optional[int],
                   tz: Optional[str], on: Optional[date] = None) -> Union[Planned, str, NoWeek]:
    """`op` planned on the team's week with today's lineup read again, and for an add the market's
    free agents (kept five minutes); a sentence is why it can't be made. A lineup that can't be read
    again is never planned on from the one held from before: that is such a sentence. `on` plans it
    on that date's day of the week (a chip's), in place of `day`. Raises the service's refusal of a
    day the week doesn't have (400 WEEK_BAD_ASK) and its 503."""
    reads = [_week(team, "lineup", strict=True), *([_pool(team, None)] if op["kind"] == "add" else [])]
    week, *pool = await asyncio.gather(*reads, return_exceptions=True)
    if isinstance(week, team_week.LineupUnread):
        return LINEUP_UNREAD
    if isinstance(week, BaseException):
        raise week
    if isinstance(week, NoWeek):                    # a bye: no matchup, whatever the search said
        return week
    if on is not None:
        day = next((d["day_index"] for d in week.body["week"]["days"] if d["date"] == on.isoformat()), None)
        if day is None:
            return f"that move is for {on.strftime('%a')} {on.month}/{on.day}, a day this week doesn't have"
    searched = pool[0] if pool else {"rows": []}
    if isinstance(searched, BaseException):
        raise searched
    asked: features.WriteAsk = {"team": team_name, "day": day, "tz": tz, "op": op}
    if _fills_today(op, day, week):
        week, asked["today"], error = await _today_plan(team, week)
        if isinstance(week, NoWeek):
            return week
        if error is not None:
            return error
    rows = searched["rows"]
    facts = await _facts(team, week, WeekDeskBase(), rows)
    answer = await _answer(features.TERMINAL_PLAN, {
        "week": team_week.facts_in(week.body), "desk": facts, "pool": rows, "ask": asked,
    }, {"team_id": team.team_id}, _check_plan)
    if (error := answer.get("error")) is not None:
        return error
    plan = answer.get("plan")
    assert plan is not None                         # _check_plan
    return Planned(plan=plan, write=WRITE.validate_python(answer.get("write")))


async def pickup_plan(team: OwnedTeamContext, add: int, drop: Optional[int], on: date, *,
                      bench: bool = False) -> Optional[features.WritePlan]:
    """What the desk says a pickup scheduled for `on` will do: whether his day's lineup is full, and who sits
    if he starts (`choice`, `over`). None when the desk can't plan it: he isn't among the free agents it
    weighs, or the week can't be read."""
    op: features.WriteOp = {"kind": "add", "fa": add, "drop": drop, "bench": bench}
    planned = await _planned(team, "", op, None, None, on=on)
    return planned.plan if isinstance(planned, Planned) else None


def _fills_today(op: features.WriteOp, day: Optional[int], week: Week) -> bool:
    """Whether an op asks for today's best lineup, which the lineup editor plans (`_today_plan`)."""
    return op["kind"] == "auto" and (op.get("week") or day in (None, week.body["today_day"])) \
        and _board_today(week) is not None


# ------------------------------- Dime's moves, sent from the terminal ------------------------------- #

# A chip's kind and the write that sends it, as the write path checks it (`proposals.for_send`)
CHIP_WRITES: dict[str, type] = {proposals.TRANSACTION: WriteTransact, proposals.SCHEDULED: WriteSchedule,
                                proposals.LINEUP: WriteLineup}
CHIP_GONE = "that move isn't on the AI desk any more"
CHIP_ELSEWHERE = "that change is applied on the AI desk"
CHIP_CHANGED = "that move can't be made as Dime proposed it any more: ask Dime again"


@dataclass(frozen=True)
class Asked:
    """What the service plans for one of the terminal's ops: the op itself, or a chip's move as the op
    that makes it, on the chip's own date, with the write that must come of it."""
    op: features.WriteOp
    day: Optional[int]
    proposal: Optional[int] = None
    write: Optional[type] = None
    on: Optional[date] = None


def write_op(op: Mapping[str, Any]) -> features.WriteOp:
    """One of the terminal's own ops as the service plans it: a `move` to a named spot is a `set` of
    that one move, and the rest go as they are."""
    if op["kind"] == "move":
        moved: features.WriteOp = {"kind": "set", "moves": [[op["p"], POSITION_MAP[op["slot"]]]]}
        return moved
    return cast(features.WriteOp, dict(op))


async def _asked(team: OwnedTeamContext, op: Mapping[str, Any], day: Optional[int]) -> Union[Asked, str]:
    """The op as the service plans it; a sentence when it is a chip that can't be sent from here: not
    this user's or this team's, no longer proposed, or one of Dime's steering chips. A chip's add or
    drop is the terminal's own `add` or `drop`, a pickup for a later day an `add` on that day, and a
    lineup a `set` of its moves on its day."""
    if op["kind"] != "chip":
        return Asked(op=write_op(op), day=day)
    try:
        row = await proposals.get(op["proposal"], team.user_id)
    except NotFoundError:
        return CHIP_GONE
    if proposals.team_of(row) != team.team_id:
        return CHIP_GONE
    if (why := proposals.not_sendable(row)) is not None:
        return why
    moved: features.WriteOp
    if row.kind == proposals.LINEUP:
        moved = {"kind": "set", "moves": [[m.player_id, m.to_slot_id] for m in proposals.row_moves(row)]}
    elif row.kind in (proposals.TRANSACTION, proposals.SCHEDULED) and row.add_player_id is not None:
        moved = {"kind": "add", "fa": row.add_player_id, "drop": row.drop_player_id,
                 "bench": op.get("bench", True) or not proposals.starts_over_idle(row)}
    elif row.kind == proposals.TRANSACTION and row.drop_player_id is not None:
        moved = {"kind": "drop", "p": row.drop_player_id}
    else:
        return CHIP_ELSEWHERE
    on = None if row.kind == proposals.TRANSACTION else row.nba_date
    return Asked(op=moved, day=None, proposal=row.id, write=CHIP_WRITES[row.kind], on=on)


async def _plan_op(team: OwnedTeamContext, team_name: str, op: Mapping[str, Any], day: Optional[int],
                   tz: Optional[str]) -> Union[tuple[Planned, Optional[int]], str, NoWeek]:
    """One of the terminal's ops planned (`_planned`), with the chip it sends if it is one. A chip
    whose move now comes out as another kind of write (a pickup whose day has come) is refused."""
    asked = await _asked(team, op, day)
    if isinstance(asked, str):
        return asked
    planned = await _planned(team, team_name, asked.op, asked.day, tz, on=asked.on)
    if isinstance(planned, (str, NoWeek)):
        return planned
    if asked.write is not None and not isinstance(planned.write, asked.write):
        return CHIP_CHANGED
    return planned, asked.proposal


# ------------------------------- the roster lock, set from the terminal ------------------------------- #

PROTECTIONS = ("protect", "unprotect")


def protection_plan(kind: Literal["protect", "unprotect"], team_name: str, player: Mapping[str, Any],
                    cancels: Sequence[str] = ()) -> LockPlan:
    """The roster lock's plan: whom it is about and what protecting him calls off."""
    who: features.TerminalPlayer = {"name": player["name"], "nbaId": player.get("nba_player_id"), "espnId": player["player_id"]}
    return LockPlan(kind=kind, team=team_name, add=LockedPlayer(who=who, team=player.get("team")), cancels=list(cancels))


def protection_refusal(kind: str, name: str, protected: bool) -> Optional[str]:
    """Why there is nothing to do."""
    if protected == (kind == "protect"):
        return f"{name} is protected already" if protected else f"{name} isn't protected"
    return None


async def _protection(team: OwnedTeamContext, league_info: LeagueInfo, op: Mapping[str, Any]) -> Union[LockPlan, str]:
    """What setting or lifting the roster lock on one of the team's players would do; a sentence is
    why there is nothing to do."""
    listed = (await RosterProtectionService.list_for_team(team)).data
    held = next((p for p in listed.players if p.espn_id == op["p"]), None) if listed else None
    if held is not None:
        # A protected player may have left the roster since: the lock can still be lifted.
        found: Mapping[str, Any] = {"name": held.name, "nba_player_id": held.nba_player_id,
                                    "player_id": held.espn_id, "team": held.team}
    else:
        try:
            # The roster ESPN has now, as the lock itself reads it: the kept week may miss a player just added there.
            found = (await RosterProtectionService.on_roster(team, league_info, op["p"])).model_dump()
        except AppError as exc:
            if exc.error_code != roster_protection.NOT_ON_ROSTER:
                raise
            return "he isn't on your roster"
    if (why := protection_refusal(op["kind"], found["name"], held is not None)) is not None:
        return why
    cancels = (await roster_protection.would_cancel(team.team_id, op["p"], found["name"])
               if op["kind"] == "protect" else [])
    return protection_plan(op["kind"], league_info.team_name, found, cancels)


async def _send_protection(team: OwnedTeamContext, league_info: LeagueInfo, kept: Mapping[str, Any]) -> tuple[bool, str]:
    """The lock set or lifted, when it would still do what was printed."""
    op = kept["op"]
    try:
        again = await _protection(team, league_info, op)
        if isinstance(again, str):
            return False, again
        if {**dumped(again), "id": kept["plan"]["id"]} != kept["plan"]:
            return False, _changed(kept["plan"])
        made = (await RosterProtectionService.protect(team, league_info, op["p"]) if op["kind"] == "protect"
                else await RosterProtectionService.unprotect(team, op["p"]))
    except AppError as exc:
        return False, exc.message
    return True, made.message


async def terminal_plan(team: OwnedTeamContext, ask: TerminalPlanReq) -> TerminalPlanResp:
    """What one of the terminal's writes would do on the team's week as ESPN holds it, kept for
    PLAN_TTL_S for its send under a new id. A write the week can't take (a player locked, a drop
    protected, a free agent nobody lists) is a 400 TERMINAL_PLAN_REFUSED with the service's
    sentence; a time zone that isn't one a 400 TZ_INVALID, a day the week doesn't have a 400
    WEEK_BAD_ASK. A team with no matchup now answers with no data."""
    team_week.check_tz(ask.tz)
    league_info = await load_owned_league_info(team)
    op = dumped(ask.op)
    locks = op["kind"] in PROTECTIONS
    made = (await _protection(team, league_info, op) if locks
            else await _plan_op(team, league_info.team_name, op, ask.day, ask.tz))
    if isinstance(made, NoWeek):
        return TerminalPlanResp(status=made.status, message=made.message, data=None)
    if isinstance(made, str):
        raise BadRequestError(PLAN_REFUSED, made)
    plan_id = secrets.randbelow(PLAN_IDS - 1) + 1
    plan: Union[KeptWritePlan, KeptLockPlan]
    if isinstance(made, LockPlan):
        plan, write = KeptLockPlan(**dict(made), id=plan_id), None
    else:
        plan, write = KeptWritePlan.model_validate({**made[0].plan, "id": plan_id}), dumped(made[0].write)
    await _keep_plan(_plan_name(team.team_id, plan_id), {
        "user_id": team.user_id, "team_id": team.team_id, "day": ask.day, "tz": ask.tz, "op": op,
        "write": write, "plan": dumped(plan),
    })
    return TerminalPlanResp(status=ApiStatus.SUCCESS, message=f"{op['kind']} planned", data=TerminalPlanData(plan=plan))


def _compared(write: Mapping[str, Any]) -> dict[str, Any]:
    """A write as two plans are compared: without the roster's version, which ESPN changes on any
    read of a board that moved, and with its moves in one order."""
    out = {k: v for k, v in write.items() if k != "roster_version"}
    if "moves" in out:
        out["moves"] = sorted(out["moves"], key=lambda m: (m["player_id"], m["from_slot_id"], m["to_slot_id"]))
    if "days" in out:
        out["days"] = [_compared(day) for day in out["days"]]
    return out


def _changed(plan: Mapping[str, Any]) -> str:
    if plan.get("kind") == "lineup":
        what = f"{plan['day']}'s lineup" if plan.get("day") else "the week's lineups"
    else:
        what = "your roster"
    return f"{what} changed since this plan: nothing sent, run it again"


SEEN_LINEUP = "ESPN has it"
SEEN_ROSTER = "ESPN made it"
UNSEEN = "sent; ESPN hasn't shown it yet, it is read again"
STALE_LINEUP = "your lineup changed on ESPN since: run it again"
STALE_ROSTER = "your roster changed on ESPN since: run it again"


def _why_not(code: str, message: str, data: Optional[Mapping[str, Any]], stale: str) -> str:
    """A refusal as the shell prints it: a stale board in the shell's own words, else the first move's reason."""
    if code == RosterStale.error_code:
        return stale
    errors = (data or {}).get("errors") if code == RosterMoveInvalid.error_code else None
    return (errors[0].get("message") if errors else None) or message


def _ir_later(day: Optional[str]) -> str:
    return f", and the move to or from IR counts from {day_label(day)}" if day else ""


async def _make_lineups(team: OwnedTeamContext, league_info: LeagueInfo, write: WriteLineups,
                        plan: Mapping[str, Any]) -> tuple[bool, str]:
    """Several days' lineups in one send. The first that isn't made ends it, and the sentence names the days ESPN has
    by then."""
    names = [day["day"] for day in plan["days"]]
    try:
        resp = await LineupEditorService.send_days(team, league_info, SendLineupsReq(days=[
            LineupDayReq(scoring_period_id=day.scoring_period_id,
                         slots=[LineupSlotReq(player_id=player, to_slot_id=slot) for player, slot in day.lineup])
            for day in write.days]))
    except AppError as exc:                          # the first day's refusal: nothing was sent
        return False, f"{names[0]}: {_why_not(exc.error_code, exc.message, exc.data, STALE_LINEUP)}"
    days = list(zip(names, resp.data.days if resp.data else []))
    made = [name for name, day in days if day.outcome in ("sent", "had_it")]
    for name, day in days:
        if day.refusal is not None:
            why = _why_not(day.refusal.code, day.refusal.message, day.refusal.data, STALE_LINEUP)
            return False, f"{name}: {why}" + (f" ({', '.join(made)} went through)" if made else "")
    unseen = [name for name, day in days if day.outcome == "sent" and not day.verified]
    if unseen:
        return True, f"{', '.join(unseen)}: {UNSEEN}"
    return True, ("ESPN has them" if len(made) > 1 else SEEN_LINEUP) + "".join(
        _ir_later(day.ir_counts_from) for _, day in days)


async def _make(team: OwnedTeamContext, league_info: LeagueInfo, write: PlanWrite,
                plan: Mapping[str, Any], proposal: Optional[int] = None) -> tuple[bool, str]:
    """The write made through the desk's own write paths, with every check they make: whether it
    was made, and the sentence the shell prints. A refusal, ESPN's or ours, is (False, why): each
    path raises its refusals, and one that answers anything but success is taken at its word. With
    `proposal` (a chip's), the path checks the write is the chip's move and marks the chip sent."""
    if isinstance(write, WriteLineups):
        return await _make_lineups(team, league_info, write, plan)
    try:
        if isinstance(write, WriteLineup):
            resp = await LineupEditorService.apply_manual(team, league_info, ApplyLineupMovesReq(
                moves=write.moves, expected_scoring_period_id=write.scoring_period_id,
                roster_version=write.roster_version, proposal_id=proposal))
        elif isinstance(write, WriteCancel):
            resp = await ScheduledPickupService.cancel(team, write.pickup)
        elif isinstance(write, WriteTransact):
            resp = await RosterTransactionService.apply(team, league_info, RosterTransactionReq(
                add_player_id=write.add, drop_player_id=write.drop,
                expected_scoring_period_id=write.scoring_period_id, roster_version=write.roster_version,
                proposal_id=proposal))
        else:
            resp = await ScheduledPickupService.schedule(team, league_info, SchedulePickupReq(
                add_player_id=write.add, drop_player_id=write.drop, scoring_period_id=write.scoring_period_id,
                proposal_id=proposal, start_over_idle=write.start_over_idle, claim_on_waivers=write.claim_on_waivers))
    except AppError as exc:                          # ServiceUnavailableError among them
        return False, _why_not(exc.error_code, exc.message, exc.data,
                               STALE_LINEUP if isinstance(write, WriteLineup) else STALE_ROSTER)
    if resp.status != ApiStatus.SUCCESS:
        return False, resp.message
    if isinstance(write, WriteCancel):          # its row names a move only when that was a claim, taken back just now
        was_claimed = isinstance(resp.data, ScheduledPickup) and resp.data.audit_id is not None
        return True, "called off, and his waiver claim on ESPN with it" if was_claimed else "called off: nothing goes to ESPN"
    if isinstance(write, WriteSchedule) or isinstance(resp.data, ScheduledPickup):      # the one makes the other
        day = plan.get("day") or "that day"
        when = (f"his claim goes in before ESPN runs them early {day}"
                if isinstance(write, WriteSchedule) and write.claim_on_waivers else f"it tries before {day}'s games")
        return True, f"queued: {when}, and the Week desk's pickups list shows how it goes"
    if resp.data is None or not resp.data.verified:
        return True, UNSEEN
    if isinstance(write, WriteLineup):
        return True, SEEN_LINEUP + _ir_later(getattr(resp.data, "ir_counts_from", None))
    return True, SEEN_ROSTER


async def _send(team: OwnedTeamContext, kept: Mapping[str, Any]) -> tuple[bool, str]:
    """A kept plan planned again on a fresh read and, when it still comes out as the same write,
    that fresh write made."""
    league_info = await load_owned_league_info(team)
    if kept["op"]["kind"] in PROTECTIONS:
        return await _send_protection(team, league_info, kept)
    try:
        made = await _plan_op(team, league_info.team_name, kept["op"], kept["day"], kept["tz"])
    except AppError as exc:                          # the week or the service couldn't be read: nothing sent
        return False, exc.message
    if isinstance(made, NoWeek):
        return False, made.message
    if isinstance(made, str):
        return False, made
    planned, proposal = made
    if _compared(planned.write.model_dump(mode="json")) != _compared(kept["write"]):
        return False, _changed(kept["plan"])
    return await _make(team, league_info, planned.write, kept["plan"], proposal)


async def terminal_send(team: OwnedTeamContext, plan_id: int) -> TerminalSentResp:
    """A kept plan sent to ESPN, once. Its op is planned again on the week read now: a plan that no
    longer comes out as the write it was kept with sends nothing, and the write made is the fresh
    one. Whether it was made is the answer (`ok`), never an error status: a refusal, ESPN's or ours,
    is `ok` false with the sentence. A plan that is gone (never made, expired, sent, forgotten, or
    another user's or team's) is a 404 TERMINAL_PLAN_GONE. A send uses its plan up, whatever it
    made."""
    started = time.perf_counter()
    name = _plan_name(team.team_id, plan_id)
    try:
        kept = await _read_plan(team, name)
        # The send that lets go of the plan is the one that makes it: of two at once, one is gone.
        if kept is None or not await _forget_plan(name):
            raise NotFoundError(PLAN_GONE, GONE)
    except shared_state.SharedStateUnavailable:
        ok, message = False, "the kept plan couldn't be reached just now: nothing sent, run it again"
    else:
        ok, message = await _send(team, kept)
    ms = int(round((time.perf_counter() - started) * 1000))
    log.info("terminal_sent", team_id=team.team_id, plan_id=plan_id, ok=ok, ms=ms)
    return TerminalSentResp(status=ApiStatus.SUCCESS, message="Sent" if ok else "Not made",
                            data=TerminalSent(ok=ok, message=message, ms=ms))


async def terminal_forget(team: OwnedTeamContext, plan_id: int) -> BaseResponse:
    """A plan let go of unsent (`n` at the y/N, `--dry`). The same answer whether it was kept or
    not; one Redis can't reach now expires on its own."""
    name = _plan_name(team.team_id, plan_id)
    try:
        if await _read_plan(team, name) is not None:
            await _forget_plan(name)
    except shared_state.SharedStateUnavailable:
        pass
    return BaseResponse(status=ApiStatus.SUCCESS, message="Forgotten")


# ------------------------------- the terminal's reads ------------------------------- #


async def current_week(team: OwnedTeamContext, read: Read = "kept") -> Union[Week, NoWeek]:
    """The team's week now, read again first as far as `read` says."""
    return await _week(team, read)


async def read_out(week: Optional[Week], facts: features.DeskFacts, ask: features.ReadAsk,
                   context: Mapping[str, Any], *, tz: Optional[str], pool: Sequence[features.MarketFreeAgent] = (),
                   games: Sequence[features.NbaGame] = (),
                   pickups: Sequence[features.StoredPickup] = ()) -> dict[str, Any]:
    """The service's answer to one read of a week as it was read, or of none (a night's games outside
    a team). `pool`, `games` and `pickups` are what the read needs beside them."""
    return dict(_drawn(await _answer(features.TERMINAL_READ, {
        "week": team_week.facts_in(week.body if week is not None else {}), "desk": facts, "ask": ask, "tz": tz,
        "pool": list(pool), "games": list(games), "pickups": list(pickups),
    }, context)))


async def terminal_read(team: OwnedTeamContext, ask: features.ReadAsk, *, tz: Optional[str], read: Read = "lineup",
                        strict: bool = False, pool: bool = False, games: Sequence[features.NbaGame] = (),
                        pickups: Sequence[features.StoredPickup] = ()) -> Union[tuple[Week, dict[str, Any]], NoWeek]:
    """A read of the team's week as ESPN holds it, read again first as far as `read` says, and that
    week. `strict`: today's lineup as it is now, or a 503 LINEUP_UNREAD. `pool`: with the market's free
    agents. An ask the week can't take is a 400 WEEK_BAD_ASK in the words the terminal prints."""
    reads = [_week(team, read, strict=strict), *([_pool(team, None)] if pool else [])]
    week, *found = await asyncio.gather(*reads, return_exceptions=True)
    if isinstance(week, team_week.LineupUnread):
        raise ServiceUnavailableError("LINEUP_UNREAD", LINEUP_UNREAD) from week
    if isinstance(week, BaseException):
        raise week
    if isinstance(week, NoWeek):                    # a bye: no matchup, whatever the search said
        return week
    searched = found[0] if found else {"rows": []}
    if isinstance(searched, BaseException):
        raise searched
    rows = searched["rows"]
    facts = await _facts(team, week, WeekDeskBase(), rows)
    return week, await read_out(week, facts, ask, {"team_id": team.team_id}, tz=tz, pool=rows, games=games,
                                pickups=pickups)
