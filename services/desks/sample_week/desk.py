"""
The sample week's asks (services/desks/sample_week), each a real team's own with the sample's facts in place
of the reads:

    GET  /week/sample              -> about()         breakouts, the teams' schedules, the finished weeks
    POST /week/sample/desk         -> desk(ask)       POST /teams/{id}/desk, with the pickups, lanes and
                                                      protected players a real desk reads apart
    POST /week/sample/desk/market  -> market(ask)     POST /teams/{id}/desk/market
    GET  /week/sample/player-lines -> player_lines(window)    GET /teams/{id}/player-lines
    POST /week/sample/actions      -> actions(ask)    GET  /teams/{id}/actions
    POST /week/sample/lane-plan    -> lane_plan(ask)  POST /teams/{id}/stream-lanes/plan
    POST /week/sample/terminal/..  -> terminal(what, ask)   GET /terminal/{id}/{what}, all but the news

`sport` asks the desk, the market and a lane's plan of another sport's sample instead (to_look_at.py).

The features service works them out as it does a real team's. It is given the sample's own prices: its
engine knows these players at today's.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from typestry import features

from cv_core.errors import NotFoundError
from schemas.common import ApiStatus
from schemas.daily_actions import DailyActionsData, DailyActionsResp
from schemas.lineup_editor import LineupState
from schemas.player_lines import PlayerLinesResp
from schemas.sample_week import (
    SampleBase,
    SampleDeskData,
    SampleDeskReq,
    SampleDeskResp,
    SampleLaneReq,
    SampleMarketReq,
    SampleWeekResp,
)
from schemas.scheduled_pickup import ScheduledPickupListData
from schemas.stream_lane import (
    LanePlayer,
    LaneProjection,
    StreamLaneListData,
    StreamLanePlan,
    StreamLanePlanOther,
    StreamLanePlanResp,
)
from schemas.terminal_reads import SampleRead, SampleReadReq, SampleReadResp, TerminalMatchup
from schemas.week_desk import WeekDeskBase, WeekDeskMarketResp
from services.moves import day_plan
from services.numbers import fantasy_client
from services.desks import team_week, terminal_reads, week_desk
from services.leagues.acquisitions import budget_block
from services.moves.daily_actions_service import (
    STREAMABLE_RATIO,
    DropValue,
    TransactionSuggestion,
    build_actions,
    drop_candidates,
    has_open_seat,
)
from services.numbers.fantasy_client import dumped
from services.moves.lineup_editor_service import planner_players, slot_counts_of, unfilled_results
from services.leagues.lineup_planner import IrAction, Plan
from services.nba.player_lines_service import PlayerLinesService
from services.desks.sample_week import to_look_at
from services.desks.sample_week import week as sample
from services.moves.move_door import RosterWriteBlocked
from services.moves.scheduled_pickup_service import attempt_window, et_at
from services.moves.stream_lane_service import (
    LaneDay,
    PendingPickup,
    PoolPlayer,
    StreamLaneInvalid,
    first_open_period,
    lane_budget,
    lane_problem,
    projections_of,
    rehold_after_for,
    solve_lanes,
    starts_left,
)
from services.sports import BASKETBALL
from cv_core.espn_vocab import normalize_nba_abbrev
from cv_core.sports import NBA, sport_of

CONTEXT = {"team": "sample"}
# The sample never moves by itself, so every ask reads the same week: the desk asks its market again
# only when the week it was weighed against is another one.
READ_AT = int(sample.NOW.timestamp() * 1000)


def _week(state: sample.State) -> week_desk.Week:
    body = sample.facts(state)
    return week_desk.Week(body=body, read_at=READ_AT, history=sample.history(),
                          boards_id=week_desk.boards_id(body["boards"]))


def _to_look_at(league: to_look_at.SampleLeague) -> week_desk.Week:
    return week_desk.Week(body=league.facts, read_at=int(league.now.timestamp() * 1000), history=league.history(),
                          boards_id=week_desk.boards_id(league.facts["boards"]))


def _looked_at(league: to_look_at.SampleLeague, week: week_desk.Week, ask: WeekDeskBase) -> features.DeskFacts:
    """The facts beside a week to look at. One with free agents is marked a sample's, so that a move with them can be
    staged: what keeps it from being sent is its board, which the desk reads too."""
    facts = week_desk.desk_facts(week, ask, now=league.now, lanes=(), pickups=(), protected=(), schedules={})
    if not league.held:
        return facts
    agents: list[Any] = [league.held.get(f.player_id, dumped(f)) for f in ask.free_agents]
    return {**facts, "schedules": league.schedules(), "sample": True, "free_agents": agents}


def _finished(period: int) -> week_desk.Week:
    found = sample.finished(period)
    if found is None:
        raise NotFoundError("WEEK_NOT_FOUND", "The sample season has no such week")
    body = {"week": found, "live": None, "matchup": None, "boards": None, "today_day": None, "verdicts": []}
    return week_desk.Week(body=body, read_at=READ_AT, history=[], boards_id=week_desk.boards_id(None))


def _facts(state: sample.State, week: week_desk.Week, ask: WeekDeskBase,
           pool: Sequence[dict[str, Any]] = ()) -> features.DeskFacts:
    schedules = sample.about().schedules
    named = {f.team for f in ask.free_agents} | {f["team"] for f in pool}
    return {**week_desk.desk_facts(
        week, ask, now=sample.NOW, lanes=state.lanes, pickups=state.pickups, protected=state.protected,
        schedules={t: [dumped(g) for g in schedules.get(t, [])] for t in named}), "sample": True}


async def _plan_day(board: LineupState, *, ir: bool) -> tuple[Plan, Sequence[IrAction]]:
    """Today's fill (after IR's moves, with `ir`) and IR's moves, as the lineup editor and today's moves
    ask for them, for today's `board`."""
    players, counts = planner_players(board), slot_counts_of(board)
    assert board.nba_date is not None       # every sample's board says its day
    body = day_plan.request(board, players, players, day=date.fromisoformat(board.nba_date), weights=None, pinned=(),
                            sitting=(), fill="espn", ir="espn" if ir else None, ir_first_=ir, reaction=None,
                            reaction_on="espn", paid=fantasy_client.paid_part(None, sport_of(board)))
    for row in body["players"]:
        row["nba_id"] = None        # priced as the board has him

    def read(answer: features.DayAnswer) -> day_plan.DayPlan:
        return day_plan.read_answer(answer, espn=players, counts=counts, fill=True, ir_first_=ir, ir=ir, reaction=None)

    planned = read(await asyncio.to_thread(fantasy_client.answer, features.DAY_PLAN, body, CONTEXT, check=read))
    assert planned.fill is not None         # asked for, so `read` has refused an answer without it
    return planned.fill, planned.ir or ()


async def desk(ask: SampleDeskReq) -> SampleDeskResp:
    """The sample desk after a press."""
    state = sample.after(ask.sent)
    today = None
    if ask.sport != NBA.key:
        league = to_look_at.league(ask.sport)
        week = _to_look_at(league)
        facts = _looked_at(league, week, ask)
        if week_desk.plans_today(ask, week):
            fill, _ = await _plan_day(league.board(league.today), ir=False)
            today = [(m.player_id, m.to_slot_id) for m in fill.moves]
    elif ask.period is not None:
        week, facts = _finished(ask.period), week_desk.FINISHED
    else:
        week = _week(state)
        facts = _facts(state, week, ask)
        if week_desk.plans_today(ask, week):
            fill, _ = await _plan_day(sample.board(state, sample.TODAY), ir=False)
            today = [(m.player_id, m.to_slot_id) for m in fill.moves]
    drawn = await week_desk.draw(week, facts, ask, week_desk.act_of(ask, today), CONTEXT)
    return SampleDeskResp(status=ApiStatus.SUCCESS, message="Sample week", data=SampleDeskData(
        **dict(drawn), pickups=ScheduledPickupListData(pending=list(state.pickups)),
        lanes=StreamLaneListData(open=list(state.lanes), recent=list(state.ended)), protected=sorted(state.protected)))


def _pool(state: sample.State, day: Optional[int]) -> list[Any]:
    """The week's free agents, or those who play on `day`, priced for it (`dumped`)."""
    found = state.free_agents()
    if day is not None:
        found = [f.model_copy(update={"live_day": f.live_values[f.game_days.index(day)]})
                 for f in found if day in f.game_days and f.live_values]
    return [dumped(f) for f in found]


async def market(ask: SampleMarketReq) -> WeekDeskMarketResp:
    """The sample's free agents weighed against the week as it is staged."""
    if ask.sport != NBA.key:
        league = to_look_at.league(ask.sport)
        week, pool = _to_look_at(league), week_desk.pool_of(league.free_agents(ask.day))
        facts = _looked_at(league, week, ask)
    else:
        state = sample.after(ask.sent)
        week, pool = _week(state), week_desk.pool_of(_pool(state, ask.day))
        facts = _facts(state, week, ask, pool["rows"])
    return WeekDeskMarketResp(status=ApiStatus.SUCCESS, message=f"{len(pool['rows'])} free agents",
                              data=await week_desk.weigh(week, facts, pool, ask, CONTEXT))


async def player_lines(window: str) -> PlayerLinesResp:
    """The sample's players' averages over `window`: anyone on its roster may be dropped to the market."""
    ids = [p["nba_id"] for who in ("free_agents", "roster") for p in sample.DATA[who] if p.get("nba_id")]
    return await PlayerLinesService.standard(ids, window)


def _swap(state: sample.State, board: LineupState) -> Optional[TransactionSuggestion]:
    """The day's pickup: the best free agent who plays tonight, into an open spot, or for the weakest
    player who doesn't play when he is worth it. A player already dropped plays tonight out, and can't
    be dropped again."""
    stays = {p["id"] for p in state.roster}
    idle = [(p, p.live_season) for p in drop_candidates(
        board, {p.player_id: p.ir_eligible for p in planner_players(board)}, state.protected)
        if p.player_id in stays and p.live_season is not None]
    tonight = [(f, f.live_day) for f in state.free_agents()
               if f.live_day is not None and not f.injured and f.acquisition_status == "free_agent"]
    if not tonight:
        return None
    pick, tonight_s = max(tonight, key=lambda found: found[1])
    if has_open_seat(sample.board(state, sample.TODAY + 1)):
        return TransactionSuggestion(pick, None)
    if not idle:
        return None
    drop, season = min(idle, key=lambda found: found[1])
    if tonight_s < STREAMABLE_RATIO * season:
        return None
    return TransactionSuggestion(pick, drop, DropValue(season, True))


async def actions(ask: SampleBase) -> DailyActionsResp:
    """What the sample team could do today."""
    state = sample.after(ask.sent)
    board = sample.board(state, sample.TODAY)
    fill, ir = await _plan_day(board, ir=True)
    adds_blocked = budget_block(board.acquisitions, sample.DATES[sample.TODAY],
                                pending=[p.nba_date for p in state.pickups])
    swap = _swap(state, board) if adds_blocked is None else None
    found = build_actions(board, fill, ir, swap,
                          pickup_game=sample.game_on(swap.pickup.team, sample.TODAY) if swap else None)
    return DailyActionsResp(status=ApiStatus.SUCCESS, message=f"{len(found)} action(s) today", data=DailyActionsData(
        lineup=board, roster_version=board.roster_version, scoring_period_id=board.scoring_period_id,
        nba_date=board.nba_date, can_write=True, unfilled=unfilled_results(fill), actions=found,
        adds_blocked=adds_blocked))


def _lane_days(first: int) -> list[LaneDay]:
    out = []
    for day in range(first, len(sample.DATES)):
        on = sample.DATES[day]
        teams = frozenset(normalize_nba_abbrev(t) for away, home, _ in sample.DATA["slate"][day] for t in (away, home))
        tip = sample.first_tip(on)
        out.append(LaneDay(sample.period_of(day), on, teams, et_at(on, tip) if tip else None))
    return out


def _lane_pool(state: sample.State) -> list[PoolPlayer]:
    """The free agents a lane may take: none another lane's spot belongs to."""
    reserved = {o.holder.player_id for o in state.lanes}
    return [PoolPlayer(f.player_id, f.name, normalize_nba_abbrev(f.team), BASKETBALL.start_slots(f.valid_positions),
                       f.avg_points_season, available_on=f.waivers_until and f.waivers_until + timedelta(days=1))
            for f in state.free_agents() if f.player_id not in reserved]


async def _lane_to_look_at(league: to_look_at.SampleLeague, holder: int) -> StreamLanePlanResp:
    """`lane_plan` in a sample to look at: no other lane or pickup, and no limit on adds."""
    now, sport = league.now.astimezone(timezone.utc), league.espn
    if sport.sport.lineup_period != "day":
        raise RosterWriteBlocked(message=f"A spot can't be streamed in {sport.sport.name.lower()} yet.",
                                 data={"reason": "sport_not_supported"})
    boards = [league.board(day) for day in range(league.today, len(league.days))]
    on_board = {p.player_id: p for p in boards[0].players}
    if holder not in on_board or on_board[holder].lineup_slot_id == sport.sport.ir_slot_id:
        raise StreamLaneInvalid()

    def lane_day(day: int) -> LaneDay:
        on, starts = league.days[day], league.first_start(league.days[day])
        teams = frozenset(t for g in league.games[day] for t in (g.home_team_id, g.away_team_id))
        return LaneDay(league.period(day), on, teams, et_at(on, starts) if starts else None)

    first = first_open_period(lane_day(league.today), now) - league.period(0)
    days = [lane_day(day) for day in range(first, len(league.days))]
    pool = [PoolPlayer(f["player_id"], f["name"], f["team"], sport.start_slots(f["valid_positions"]), f["avg_points_season"],
                       available_on=f["waivers_until"] and date.fromisoformat(f["waivers_until"]) + timedelta(days=1))
            for f in league.free_agents()]
    (nights, turns), (_, tonight) = league.nights(first), league.nights(league.today)
    board, budget, rehold = boards[first - league.today], lane_budget(None, days, ()), rehold_after_for(None)
    problem = lane_problem(board, [holder], pool, days, (), budget, rehold, day_values=nights, turns=turns,
                           starts_left=starts_left(boards[0], days[0].nba_date, tonight, sport))
    plan = await solve_lanes(problem, {**CONTEXT, "caller": "stream_lanes"})
    players = {p["id"]: LanePlayer(player_id=p["id"], name=p["name"], team=p["team"], nba_player_id=p["id"])
               for p in (*league.data["roster"], *league.data["free_agents"])}
    [mine] = projections_of(plan, days, players, adds_left=budget.adds, rehold_after=rehold, now=now)
    window = attempt_window(days[0].nba_date, first_tip=league.first_start)
    return _planned(players[holder], days, max(window.not_before_at, now), mine, [])


def _planned(holder: LanePlayer, days: Sequence[LaneDay], decides_at: datetime, mine: LaneProjection,
             others: list[StreamLanePlanOther]) -> StreamLanePlanResp:
    return StreamLanePlanResp(
        status=ApiStatus.SUCCESS, message=f"Projected gain {mine.gain:+.1f} with {mine.adds} add(s)",
        data=StreamLanePlan(holder=holder, start_period=days[0].period, end_period=days[-1].period,
                            end_date=days[-1].nba_date, first_decision_at=decides_at, projection=mine, others=others))


async def lane_plan(ask: SampleLaneReq) -> StreamLanePlanResp:
    """What a stream lane on a player's spot would do, planned with the lanes already running."""
    if ask.sport != NBA.key:
        return await _lane_to_look_at(to_look_at.league(ask.sport), ask.player_id)
    state = sample.after(ask.sent)
    board = sample.board(state, sample.TODAY + 1)       # a lane starts tomorrow, on tomorrow's roster
    holder = sample.lane_spot(state, ask.player_id)
    now = sample.NOW.astimezone(timezone.utc)
    first = first_open_period(_lane_days(sample.TODAY)[0], now) - sample.period_of(0)
    days = _lane_days(first)
    on_board = {p.player_id for p in board.players}
    together = [o for o in state.lanes if o.status == "active" and o.holder.player_id in on_board]
    pending = [PendingPickup(p.id, p.scoring_period_id, p.nba_date, p.add.player_id, p.drop and p.drop.player_id)
               for p in state.pickups]
    nights: dict[int, tuple[Optional[float], ...]] = {}
    for f in state.free_agents():
        priced = dict(zip(f.game_days, f.live_values or ()))
        nights[f.player_id] = tuple(priced.get(first + i) for i in range(len(days)))
    budget, rehold = lane_budget(board.acquisitions, days, pending), rehold_after_for(board.acquisitions)
    problem = lane_problem(board, [*(o.holder.player_id for o in together), holder], _lane_pool(state), days,
                           pending, budget, rehold, day_values=nights)
    plan = await solve_lanes(problem, {**CONTEXT, "caller": "stream_lanes"})
    players = {p["id"]: LanePlayer(player_id=p["id"], name=p["name"], team=p["team"], nba_player_id=p["nba_id"])
               for p in (*state.roster, *sample.DATA["free_agents"])}
    *shared, mine = projections_of(plan, days, players, adds_left=budget.adds, rehold_after=rehold, now=now)
    return _planned(players[holder], days, max(sample.window_for(first).not_before_at, now), mine,
                    [StreamLanePlanOther(lane_id=o.id, holder=o.holder, projection=p) for o, p in zip(together, shared)])


async def terminal(what: SampleRead, ask: SampleReadReq) -> SampleReadResp:
    """What the terminal reads of the sample team. No chance to win: the sample's prices are its own."""
    team_week.check_tz(ask.tz)
    if what == "today":
        found = (await actions(ask)).data
        assert found is not None                # the sample always has a today
        moves = terminal_reads.todays_moves(found, ask.tz)
        return SampleReadResp(status=ApiStatus.SUCCESS, message="Sample team", data=moves)
    state = sample.after(ask.sent)
    week = _week(state)
    pool = _pool(state, None) if what == "fa" else []
    slate: list[features.NbaGame] = []
    pickups: list[features.StoredPickup] = []
    read: features.ReadAsk
    if what == "matchup":
        read = {"what": "matchup", "day": ask.day}
    elif what == "fa":
        read = {"what": "free_agents", "day": ask.day, "pos": ask.pos, "n": ask.n, "status": ask.status}
    elif what == "roster":
        read = {"what": "roster", "them": ask.them}
    elif what == "games":
        on = terminal_reads.night(ask.when, sample.DATES[sample.TODAY])
        read, slate = {"what": "games", "date": on.isoformat()}, sample.games(on)
    else:
        read = {"what": "pickups"}
        pickups = terminal_reads.pickup_rows(ScheduledPickupListData(pending=list(state.pickups)))
    answer = await week_desk.read_out(week, _facts(state, week, WeekDeskBase(), pool), read, CONTEXT, tz=ask.tz,
                                      pool=pool, games=slate, pickups=pickups)
    data = TerminalMatchup(**answer, chance=None, age=0) if what == "matchup" else answer
    return SampleReadResp.model_validate({"status": ApiStatus.SUCCESS, "message": "Sample team", "data": data})


def about() -> SampleWeekResp:
    return SampleWeekResp(status=ApiStatus.SUCCESS, message="Sample week", data=sample.about())
