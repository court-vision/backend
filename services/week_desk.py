"""
The Week desk, worked out on the features service ("Facts in Python, processing in Rust"; the
browser-math plan's steps 2 to 4). The browser holds what the user has chosen and draws the answer;
nothing about lineups, drops, adds or the score is worked out there or here.

    POST /teams/{team_id}/desk          -> desk(team, ask)      a press and everything the desk draws after it
    POST /teams/{team_id}/desk/market   -> market(team, ask)    the free agents weighed against that week
    GET  /terminal/{team_id}/macros/{name} -> terminal_macro(team, name, ...)    who a terminal macro names
    GET  /terminal/{team_id}/{read}     -> terminal_read(team, ask, ...)    what the terminal reads of the week

What goes with each ask (`fantasy::desk::state::DeskFacts`, beside the week's own facts):

- **The week** (services/team_week.py), kept between presses (services/week_hold.py). The ask says
  how much of it to read again (`Read`): nothing for a press; tonight's box scores when a line of a
  rostered player's is pushed or the live timer comes round; ESPN's board for today too on the
  lineup timer; everything on opening the desk, coming back to the tab and after a send. Each reads
  what the one before it does. A timer's read that fails leaves the week it had, with the time it
  was read, and the desk's status line says how old that is. A finished week (`period`) is its
  stored lineups, and nothing on it moves.
- **What changes without ESPN**, read on every ask: the open stream lanes, the pickups still to be
  made, the players the user protected.
- **The free agents the ask names**, as the searches gave them to the browser, with their teams'
  games over the week for who they play.
- **Today's moves on screen**, as the browser was given them: staging one is the service's to do.

The terminal's macros (`@fa:5`, `@worst`, `@out`, `@idle`, `@bench`, `@opp`; the terminal's step 2b)
are answered on the same week with nothing staged: the terminal sends what it changes straight to
ESPN, never to the tray. Each reads today's lineup and tonight's box scores again (`Read` "lineup"),
and never names anyone on a lineup held from before: a board ESPN won't give now is the macro's
`error`. `@fa` weighs the market's own search. The terminal's other reads (`matchup`, `fa`, `roster`,
`games`, `pickups`) are on that week too; services/terminal_reads.py is each command's own.

Autoslot's plan for today is the lineup editor's own fill (`LineupEditorService.plan_today`), which
knows ESPN's locks and Dime's pins; the service plans the other days. When ESPN's board isn't the one
the kept week has, the week is read again first, so the plan lands on the lineup it was made for.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from typing import Any, Callable, Collection, Mapping, Optional, Sequence, Union

from api.deps import OwnedTeamContext, load_owned_league_info
from core.errors import AppError, NotFoundError, ServiceUnavailableError
from core.inflight import write_stamp
from core.logging import get_logger
from core.nba_calendar import EASTERN
from db.base import run_db
from db.models.nba.games import FANTASY_SEASON_TYPES, Game
from schemas.common import ApiStatus
from schemas.scheduled_pickup import ScheduledPickup
from schemas.stream_lane import StreamLane
from schemas.streamer import StreamerMode, StreamerPlayerResp
from schemas.team_week import MacroName, TerminalMacroResp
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
from services import fantasy_client, roster_protection, team_week, week_hold
from services.lineup_editor_service import LineupEditorService
from services.matchup_service import MatchupService
from services.past_week_service import PastWeekService
from services.scheduled_pickup_service import ScheduledPickupService
from services.stream_lane_service import StreamLaneService
from services.streamer_service import StreamerService

log = get_logger("week_desk")

DESK = "week_desk"
MARKET = "week_desk_market"
MACRO = "terminal_macro"
READ = "terminal_read"

WEEK = "week"
# The market's free agents: the service weighs the best 150 of a list.
POOL_SIZE = 150
POOL_TTL_S = 5 * 60.0
# The desk's timers read tonight's scores and today's lineup again. The later days and the stored
# scores come only with the whole week, so a timer reads it all once it was last read this long ago.
WHOLE_FOR_S = 15 * 60.0
# All the desk reads beside a finished week: nothing on it moves.
FINISHED: Mapping[str, Any] = {"finished": True}


@dataclass(frozen=True)
class Week:
    """One read of a team's week, as it is kept."""
    body: dict[str, Any]                         # `services.team_week.Facts.body`
    read_at: int                                 # epoch ms
    history: list[dict[str, Any]]                # the matchup's stored scores, one a morning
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


async def _history(team: OwnedTeamContext, week: Mapping[str, Any]) -> list[dict[str, Any]]:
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
    points = [p.model_dump(mode="json") for p in (found.data.history if found.data else [])]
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
        body = await team_week.with_today(team, body, strict=strict)
        if body is None:
            return None, False
    try:
        return await team_week.with_live(team, body), True
    except Exception as exc:
        log.warning("week_desk_live_failed", team_id=team.team_id, error=f"{type(exc).__name__}: {exc}")
        return body, False


async def _week(team: OwnedTeamContext, read: Read, *, strict: bool = False) -> Union[Week, NoWeek]:
    """The team's week, read again as far as `read` says. Raises the provider's errors when the
    whole week has to be read and can't be, unless a timer asked: it gets the week that was kept, as
    old as it is. `strict` (the terminal's asks) never falls back on a kept read: today's board that
    can't be read now raises `team_week.LineupUnread`, and so does a whole week that can't be."""
    stamp = write_stamp()
    kept = None if read == "all" else await week_hold.take(team.user_id, team.team_id, WEEK)
    week = Week(**kept) if kept is not None else None
    if week is not None and read == "kept":
        return week
    if week is not None and _now_ms() - week.whole_at < WHOLE_FOR_S * 1000:
        body, fresh = await _again(team, week.body, read, strict)
        if body is not None:
            week = replace(week, body=body, read_at=_now_ms() if fresh else week.read_at,
                           boards_id=boards_id(body["boards"]))
            await week_hold.keep(team.user_id, team.team_id, WEEK, asdict(week), stamp)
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
    now = _now_ms()
    week = Week(body=facts.body, read_at=now, history=await _history(team, facts.body["week"]),
                boards_id=boards_id(facts.body["boards"]), whole_at=now)
    await week_hold.keep(team.user_id, team.team_id, WEEK, asdict(week), stamp)
    return week


async def _finished(team: OwnedTeamContext, period: int) -> Union[Week, NoWeek]:
    """A finished week, from its stored lineups."""
    stamp = write_stamp()
    what = f"past:{period}"
    kept = await week_hold.take(team.user_id, team.team_id, what)
    if kept is not None:
        return Week(**kept)
    found = await PastWeekService.week(team, period)
    if found.status != ApiStatus.SUCCESS or found.data is None or not found.data.days:
        return NoWeek(found.status, found.message)
    body = {"week": found.data.model_dump(mode="json"), "live": None, "matchup": None, "boards": None,
            "today_day": None, "verdicts": []}
    week = Week(body=body, read_at=_now_ms(), history=[], boards_id=boards_id(None))
    await week_hold.keep(team.user_id, team.team_id, what, asdict(week), stamp)
    return week


def _board_today(week: Week) -> Optional[dict[str, Any]]:
    today = week.body["today_day"]
    return week.body["boards"][today] if today is not None else None


def _dates(week: Week) -> list[date]:
    days = sorted(week.body["week"]["days"], key=lambda d: d["day_index"])
    return [date.fromisoformat(d["date"]) for d in days]


def _periods(week: Week) -> list[Optional[int]]:
    """ESPN's number for each day, counted from a board that knows its own."""
    dates = _dates(week)
    for board in week.body["boards"] or ():
        if board and board["scoring_period_id"] is not None and board["nba_date"]:
            at = date.fromisoformat(board["nba_date"])
            return [board["scoring_period_id"] + (d - at).days for d in dates]
    return [None] * len(dates)


def _playing(week: Week) -> bool:
    live = week.body["live"]
    if live is None:
        return False
    rows = [*live["your_team"]["roster"], *live["opponent_team"]["roster"]]
    return any((p.get("live") or {}).get("game_status") == 2 for p in rows)


# ------------------------------- the desk's own facts ------------------------------- #


def _games(teams: Sequence[str], start: date, end: date) -> dict[str, list[dict[str, Any]]]:
    """Each team's games from `start` to `end`: who they play, and whether it has tipped."""
    out: dict[str, list[dict[str, Any]]] = {t: [] for t in teams}
    for g in Game.get_teams_games([t.upper() for t in teams], start, end, FANTASY_SEASON_TYPES):
        for t in teams:
            if t.upper() in (g.home_team_id, g.away_team_id):
                home = g.home_team_id == t.upper()
                out[t].append({"date": g.game_date.isoformat(), "home": home, "status": g.status,
                               "opponent": g.away_team_id if home else g.home_team_id})
    return out


def desk_facts(week: Week, ask: WeekDeskBase, *, now: datetime, lanes: Sequence[StreamLane],
               pickups: Sequence[ScheduledPickup], protected: Collection[int],
               schedules: Mapping[str, Any]) -> dict[str, Any]:
    """What the desk reads beside the week, as the service takes it (`fantasy::desk::state::DeskFacts`)."""
    board = _board_today(week)
    return {
        "now": now.astimezone(EASTERN).replace(tzinfo=None).isoformat(timespec="seconds"),
        "free_agents": [f.model_dump(mode="json") for f in ask.free_agents],
        "schedules": schedules,
        "lanes": [lane.model_dump(mode="json") for lane in lanes],
        "pickups": [{"add": {"id": p.add.player_id, "name": p.add.name}, "drop": p.drop and p.drop.player_id,
                     "date": p.nba_date.isoformat()} for p in pickups],
        "protected": sorted(protected),
        "adds": board and board["acquisitions"],
        "history": week.history,
    }


async def _facts(team: OwnedTeamContext, week: Week, ask: WeekDeskBase,
                 pool: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """`pool`: the market's free agents, whose schedules are read with those of the ones named."""
    dates = _dates(week)
    teams = sorted({t for t in [*(f.team for f in ask.free_agents), *(f["team"] for f in pool)] if t})

    async def games() -> dict[str, list[dict[str, Any]]]:
        return await run_db("week_desk.games", _games, teams, dates[0], dates[-1]) if teams else {}

    lanes, pickups, protected, schedules = await asyncio.gather(
        StreamLaneService.list_for_team(team), ScheduledPickupService.list_for_team(team),
        roster_protection.ids(team.team_id), games())
    return desk_facts(week, ask, now=datetime.now(EASTERN), lanes=lanes.data.open, pickups=pickups.data.pending,
                      protected=protected, schedules=schedules)


# ------------------------------- the asks ------------------------------- #


async def _answer(kind: str, body: Mapping[str, Any], context: Mapping[str, Any],
                  check: Callable[[Mapping[str, Any]], None]) -> dict[str, Any]:
    """The service's answer, without its own timings. Its refusal of the ask (422 WEEK_BAD_ASK, a
    day the week doesn't have) is the caller's 400; a service that can't answer is 503
    WEEK_UNAVAILABLE."""
    try:
        answer = await asyncio.to_thread(fantasy_client.answer, kind, body, dict(context), check=check)
    except ServiceUnavailableError:
        raise ServiceUnavailableError(team_week.UNAVAILABLE, "The week couldn't be worked out just now. "
                                                             "Try again in a minute.") from None
    return {k: v for k, v in answer.items() if k not in ("ms", "waited_ms")}


def _check_desk(answer: Mapping[str, Any]) -> None:
    for key in ("choices", "source", "grid"):
        if not isinstance(answer.get(key), dict):
            raise ValueError(f"an answer without its {key}")


def _check_market(answer: Mapping[str, Any]) -> None:
    for key in ("rows", "drops"):
        if not isinstance(answer.get(key), list):
            raise ValueError(f"an answer without its {key}")


async def draw(week: Week, facts: Mapping[str, Any], ask: WeekDeskReq, act: Optional[dict[str, Any]],
               context: Mapping[str, Any], plan_error: Optional[str] = None) -> WeekDeskData:
    """Everything the desk draws after `act`, on a week as it was read and the desk's own facts."""
    answer = await _answer(DESK, {
        "week": week.body, "desk": {**facts, "moves": [r.model_dump(mode="json") for r in ask.rows]}, "act": act,
        "choices": ask.choices.model_dump(mode="json", by_alias=True),
        "look": ask.look.model_dump(mode="json", by_alias=True),
    }, context, _check_desk)
    live = week.body["live"]
    return WeekDeskData(
        desk=answer, period=week.body["week"]["matchup_period"], boards_id=week.boards_id,
        boards=None if ask.boards == week.boards_id else week.body["boards"] or [],
        today_day=week.body["today_day"], periods=_periods(week), read_at=week.read_at,
        live_age_ms=live and live["live_age_ms"], playing=_playing(week), plan_error=plan_error)


def act_of(ask: WeekDeskReq) -> Optional[dict[str, Any]]:
    """The press as the service reads it (`fantasy::desk::choices::Act`)."""
    return ask.act.model_dump(mode="json", by_alias=True) if ask.act is not None else None


def plans_today(ask: WeekDeskReq, week: Week) -> bool:
    """Whether the press asks for today's lineup, which the lineup editor plans."""
    return isinstance(ask.act, ActAutoslot) and week.body["today_day"] in ask.act.days \
        and _board_today(week) is not None


async def _today_plan(team: OwnedTeamContext, week: Week) -> tuple[Union[Week, NoWeek], Optional[list], Optional[str]]:
    """Today's lineup filled by the lineup editor, [player id, slot id] each, on the week it was made
    for; or why it couldn't be."""
    try:
        found = await LineupEditorService.plan_today(team, await load_owned_league_info(team))
    except AppError as exc:
        return week, None, exc.message
    plan = found.data
    if plan is None:
        return week, None, found.message
    if plan.roster_version != _board_today(week)["roster_version"]:
        week = await _week(team, "all")
        board = _board_today(week) if isinstance(week, Week) else None
        if board is None or board["roster_version"] != plan.roster_version:
            return week, None, "Your lineup changed on ESPN while it was being planned: try again."
    return week, [[m.player_id, m.to_slot_id] for m in plan.moves], None


async def desk(team: OwnedTeamContext, ask: WeekDeskReq) -> WeekDeskResp:
    """The desk after a press: the choices it leaves and everything to draw. An ask that names a day
    the week doesn't have is refused 400 WEEK_BAD_ASK; a team with no matchup now has no data."""
    finished = ask.period is not None
    week = await (_finished(team, ask.period) if finished else _week(team, ask.read))
    act, plan_error = act_of(ask), None
    if isinstance(week, Week) and plans_today(ask, week):
        week, act["today"], plan_error = await _today_plan(team, week)
    if isinstance(week, NoWeek):
        return WeekDeskResp(status=week.status, message=week.message, data=None)
    facts = FINISHED if finished else await _facts(team, week, ask)
    return WeekDeskResp(status=ApiStatus.SUCCESS, message="Week fetched",
                        data=await draw(week, facts, ask, act, {"team_id": team.team_id}, plan_error))


async def _pool(team: OwnedTeamContext, day: Optional[int]) -> dict[str, Any]:
    """The free agents a market lists: the week's, or a day's. Kept for POOL_TTL_S, as the search
    asks the provider."""
    stamp = write_stamp()
    what = "pool" if day is None else f"pool:{day}"
    kept = await week_hold.take(team.user_id, team.team_id, what)
    if kept is not None:
        return kept
    found = await StreamerService.find_streamers(
        league_info=await load_owned_league_info(team), fa_count=POOL_SIZE, exclude_injured=True,
        mode=StreamerMode.WEEK if day is None else StreamerMode.DAILY, target_day=day, team_id=team.team_id)
    rows = [f.model_dump(mode="json") for f in (found.data.streamers if found.data else [])]
    pool = pool_of(rows)
    if found.status == ApiStatus.SUCCESS:
        await week_hold.keep(team.user_id, team.team_id, what, pool, stamp, ttl_s=POOL_TTL_S)
    return pool


def _market_ask(ask: WeekDeskMarketReq) -> dict[str, Any]:
    """The ask as `fantasy::desk::pool::PoolAsk` reads it."""
    if ask.ask == "day":
        return {"ask": "day", "day": ask.day}
    if ask.ask == "drops":
        return {"ask": "drops", "player": ask.player, "day": ask.day, "from": ask.from_}
    if ask.ask == "replace":
        return {"ask": "replace", "player": ask.player, "from": ask.from_}
    return {"ask": "week"}


def pool_of(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Free agents as a market lists them, with what the browser compares them by."""
    return {"id": _digest(rows), "rows": rows}


async def weigh(week: Week, facts: Mapping[str, Any], pool: Mapping[str, Any], ask: WeekDeskMarketReq,
                context: Mapping[str, Any]) -> WeekDeskMarketData:
    """`pool` (`pool_of`) weighed against a week as it was read, with what the user has staged on it."""
    rows = pool["rows"]
    if ask.ask == "drops":
        # one player against the roster: he may have come from today's moves rather than a list
        listed = {r["player_id"] for r in rows}
        rows = rows + [f.model_dump(mode="json") for f in ask.free_agents if f.player_id not in listed]
    answer = await _answer(MARKET, {
        "week": week.body, "desk": facts, "pool": rows, "ask": _market_ask(ask),
        "choices": ask.choices.model_dump(mode="json", by_alias=True),
    }, context, _check_market)
    return WeekDeskMarketData(market=answer, pool_id=pool["id"],
                              pool=None if ask.pool == pool["id"] else [StreamerPlayerResp(**r) for r in pool["rows"]])


async def market(team: OwnedTeamContext, ask: WeekDeskMarketReq) -> WeekDeskMarketResp:
    """The free agents weighed against the week as the user has it staged."""
    week, pool = await asyncio.gather(_week(team, "kept"), _pool(team, ask.day))
    if isinstance(week, NoWeek):
        return WeekDeskMarketResp(status=week.status, message=week.message, data=None)
    return WeekDeskMarketResp(status=ApiStatus.SUCCESS, message=f"{len(pool['rows'])} free agents",
                              data=await weigh(week, await _facts(team, week, ask, pool["rows"]), pool, ask,
                                               {"team_id": team.team_id}))


# ------------------------------- the terminal's macros ------------------------------- #


# What the terminal says when today's board can't be read from ESPN now: nothing it prints of a lineup
# is from one held from before.
LINEUP_UNREAD = "today's lineup can't be read from ESPN just now: try again in a minute"


def _check_macro(answer: Mapping[str, Any]) -> None:
    if not isinstance(answer.get("picks"), list) and not isinstance(answer.get("error"), str):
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
        return TerminalMacroResp(status=ApiStatus.SUCCESS, message=f"@{name}", data={"error": LINEUP_UNREAD})
    if isinstance(week, BaseException):
        raise week
    if isinstance(week, NoWeek):                    # a bye: no matchup, whatever the search said
        return TerminalMacroResp(status=week.status, message=week.message, data=None)
    if pool and isinstance(pool[0], BaseException):
        raise pool[0]
    rows = pool[0]["rows"] if pool else []
    facts = await _facts(team, week, WeekDeskBase(), rows)
    answer = await _answer(MACRO, {
        "week": week.body, "desk": facts, "pool": rows, "ask": {"name": name, "n": n, "day": day, "tz": tz},
    }, {"team_id": team.team_id}, _check_macro)
    return TerminalMacroResp(status=ApiStatus.SUCCESS, message=f"@{name}", data=answer)


# ------------------------------- the terminal's reads ------------------------------- #


async def current_week(team: OwnedTeamContext, read: Read = "kept") -> Union[Week, NoWeek]:
    """The team's week now, read again first as far as `read` says."""
    return await _week(team, read)


async def read_out(week: Optional[Week], facts: Mapping[str, Any], ask: Mapping[str, Any],
                   context: Mapping[str, Any], **given: Any) -> dict[str, Any]:
    """The service's answer to one read (`fantasy::terminal::read::ReadAsk`) of a week as it was read,
    or of none (a night's games outside a team). `given`: what the read needs beside them (`tz`,
    `pool`, `games`, `pickups`)."""
    return await _answer(READ, {"week": week.body if week is not None else {}, "desk": facts, "ask": ask, **given},
                         context, lambda answer: None)


async def terminal_read(team: OwnedTeamContext, ask: Mapping[str, Any], *, read: Read = "lineup",
                        strict: bool = False, pool: bool = False,
                        **given: Any) -> Union[tuple[Week, dict[str, Any]], NoWeek]:
    """A read of the team's week as ESPN holds it, read again first as far as `read` says, and that
    week. `strict`: today's lineup as it is now, or a 503 LINEUP_UNREAD. `pool`: with the market's free
    agents. An ask the week can't take is a 400 WEEK_BAD_ASK in the words the terminal prints."""
    week, *found = await asyncio.gather(_week(team, read, strict=strict), *([_pool(team, None)] if pool else []),
                                        return_exceptions=True)
    if isinstance(week, team_week.LineupUnread):
        raise ServiceUnavailableError("LINEUP_UNREAD", LINEUP_UNREAD) from week
    if isinstance(week, BaseException):
        raise week
    if isinstance(week, NoWeek):                    # a bye: no matchup, whatever the search said
        return week
    if found and isinstance(found[0], BaseException):
        raise found[0]
    rows = found[0]["rows"] if found else []
    facts = await _facts(team, week, WeekDeskBase(), rows)
    return week, await read_out(week, facts, ask, {"team_id": team.team_id}, pool=rows, **given)
