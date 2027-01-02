"""
services.moves.daily_actions_service without ESPN, Postgres or the features service: the board read is a
prebuilt LineupState, the free-agent search a prebuilt StreamerResp (or an exception), the day's
plan the engine's answer as `harness.plan` (a `DayPlan`, or an exception), the swap its answer as
`harness.swap` ((pickup id, drop id, DropValue), None, or an exception), the games lookup and the
calendar plain fakes.

Since Rust plan step 7c the fill, IR and the swap are the features service's alone (its own tests
hold their rules). Covered here: the non-ESPN answer, what the plan and the swap are asked with
(our verdicts, Dime's holds, IR first, the drop candidates and the evidence behind them, the
protected players), the plan's chains as rows, the IR rows, the swap's row and its copy, every guard
in front of the swap (day, value kind, the league's adds), row order, ids, an engine that can't
answer, and the pure rules that stay ours (`weigh_drop`, `drop_candidates`, seats).
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import BadRequestError, ServiceUnavailableError
from cv_core.nba_calendar import EASTERN
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp, StreamerResp
from services.sports import BASKETBALL
from services.moves import daily_actions_service as svc
from services.moves import day_plan
from services.numbers import fantasy_client
from services.moves.lineup_editor_service import _slot_name
from services.leagues.lineup_planner import Unfilled
from services.leagues.providers.capabilities import unavailable_message

PG, SG, C, UT, BE, IR = 0, 1, 4, 11, 12, 13
COUNTS = {"0": 1, "1": 1, "4": 1, "11": 1, "12": 2, "13": 1}   # seven seats, IR included
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=552315826, team_name="GloatingSoap369", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=1)
YAHOO = LeagueInfo(provider=FantasyProvider.YAHOO, league_id=1, team_name="Y", year=2027)
TEAM = SimpleNamespace(team_id=21, user_id=11, league_info_json="{}", league_id=None, league=None)
OPENING = date(2026, 10, 20)   # a Tuesday


def player(pid, name, slot, *, eligible=(PG, SG, UT, BE, IR), game=True, status=None, injured=False,
           locked=False, value=20.0, team="DEN", tip="19:30", pos=None, source="rolling"):
    return LineupPlayer(
        player_id=pid, nba_player_id=pid * 10, name=name, team=team, lineup_slot_id=slot, lineup_slot=_slot_name(slot),
        eligible_slot_ids=list(eligible), eligible_slots=[_slot_name(s) for s in eligible], injured=injured,
        injury_status=status, lineup_locked=locked, has_game_today=game, opponent="vs LAL" if game else None,
        game_time_et=tip if game else None, game_started=False, locked=locked,
        playable=game and (status or "ACTIVE").upper() != "OUT", avg_points=value, value_kind="fpts",
        value_source=source, default_position_id=pos,
    )


def returning(pid, name, slot=BE, *, team="IND"):
    """A player we know nothing about yet, as the board shows him: back from a lost
    season (no rolling games, no qualifying baseline), so 0.0 and no source."""
    return player(pid, name, slot, game=False, value=0.0, team=team, source=None)


def full_board(overrides=None):
    """Seven players for seven seats: nobody can be added without a drop."""
    base = {
        1: player(1, "P1", PG), 2: player(2, "P2", SG), 5: player(5, "P5", C, eligible=(C, UT, BE, IR)),
        8: player(8, "P8", UT), 11: player(11, "P11", BE), 12: player(12, "P12", BE),
        14: player(14, "P14", IR, status="OUT"),
    }
    base.update(overrides or {})
    return list(base.values())


def state(players, *, nba_date="2026-10-20", can_write=True, reason=None, version="v1", limits=None,
          acquisitions=None):
    return LineupState(
        provider=FantasyProvider.ESPN, team_name="GloatingSoap369", espn_team_id=1, nba_date=nba_date,
        scoring_period_id=1, scoring_period_source="provider", first_game_time_et="19:00", slot_counts=COUNTS,
        slots=[], lock_type="INDIVIDUAL_GAME", players=players, can_write=can_write, write_blocked_reason=reason,
        roster_version=version, fetched_at="now", position_limits=limits or {}, acquisitions=acquisitions,
    )


def pick(pid, name="FA", *, status="free_agent", value=20.0, team="LAL", score=50.0, game_days=(0, 3), pos=None,
         live=None):
    """`live`: what the live projection expects of him on each of `game_days` (the first is tonight)."""
    return StreamerPlayerResp(
        player_id=pid, nba_player_id=pid * 10, name=name, team=team, valid_positions=["PG"],
        avg_points_last_n=value, avg_points_season=value or 0.0, avg_source="rolling", games_remaining=len(game_days),
        has_b2b=False, b2b_game_count=0, game_days=list(game_days), streamer_score=score, injured=False,
        acquisition_status=status, default_position_id=pos,
        live_day=live[0] if live else None, live_values=list(live) if live else None,
        live_week=sum(live) if live else None,
    )


def pool(*streamers, start=OPENING, target_day=0, value_kind="fpts"):
    return StreamerResp(status=ApiStatus.SUCCESS, message="ok", data=StreamerData(
        matchup_number=1, current_day_index=target_day, game_span=6, start_date=start,
        end_date=start + timedelta(days=5), upcoming=True, avg_days=7, mode=StreamerMode.DAILY,
        target_day=target_day, teams_with_b2b=[], streamers=list(streamers), value_kind=value_kind,
    ))


NO_POOL = StreamerResp(status=ApiStatus.SUCCESS, message="No matchup on the calendar", data=None)
LAL_HOME = SimpleNamespace(home_team_id="LAL", away_team_id="BOS", start_time_et=time(19, 30))


# The engine's day plan as `day_plan.plan` reads it back: the fill's moves, IR's actions
def start(pid, to, note="vs LAL · 7:30 PM", frm=BE):
    return svc.Move(pid, frm, to, role="start", note=note)


def bench(pid, frm, note="no game today"):
    return svc.Move(pid, frm, BE, role="bench", note=note)


def ir_in(pid, frm, note="OUT"):
    return svc.IrAction("ir_in", pid, svc.Move(pid, frm, IR, role="shift", note=note))


def ir_out(pid, to=BE):
    if to is None:
        return svc.IrAction("ir_out", pid, None, "roster_full")
    return svc.IrAction("ir_out", pid, svc.Move(pid, IR, to, role="shift", note="Healthy"))


def planned(*moves, ir=(), unfilled=()):
    return day_plan.DayPlan(fill=svc.Plan(tuple(moves), tuple(unfilled), ""), ir=tuple(ir))


@pytest.fixture
def harness(monkeypatch):
    from services.numbers import stream_rank

    h = SimpleNamespace(board=None, pool=NO_POOL, find_calls=[], games=[], game_days={},
                        verdicts=[], verdicts_error=None, verdict_calls=[], pending=[], pending_error=None,
                        plan=planned(), plan_calls=[], swap=None, swap_calls=[],
                        now=datetime(2026, 10, 20, 16, tzinfo=timezone.utc))        # noon ET, before any tip

    async def fake_today(nba_ids, game_date):
        h.verdict_calls.append((sorted(nba_ids), game_date))
        if h.verdicts_error is not None:
            raise h.verdicts_error
        return list(h.verdicts)

    async def fake_read(team_id, league_info, **kwargs):
        if isinstance(h.board, Exception):
            raise h.board
        return h.board

    async def fake_find(league_info, **kwargs):
        h.find_calls.append(kwargs)
        if isinstance(h.pool, Exception):
            raise h.pool
        return h.pool

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def fake_pending(team_id):
        if h.pending_error is not None:
            raise h.pending_error
        return list(h.pending)

    async def fake_plan(state_, league_info, **kwargs):
        h.plan_calls.append(kwargs)
        if kwargs.get("day") is None and not state_.nba_date:   # as the service: no day, nothing to plan
            raise BadRequestError("LINEUP_NO_DAY", "This board has no game day, so there is nothing to plan.")
        if isinstance(h.plan, Exception):
            raise h.plan
        return h.plan

    async def fake_swap(state_, pool_, league_info, **kwargs):
        h.swap_calls.append(kwargs)
        if isinstance(h.swap, Exception):
            raise h.swap
        if h.swap is None:
            return None
        pickup_id, drop_id, value = (*h.swap, None)[:3]
        pickup = next(s for s in pool_.streamers if s.player_id == pickup_id)
        drop = next(p for p in state_.players if p.player_id == drop_id) if drop_id is not None else None
        return svc.TransactionSuggestion(pickup, drop, value)

    monkeypatch.setattr(svc, "_now", lambda: h.now)
    monkeypatch.setattr("services.leagues.lineup_read_service.LineupReadService.read", staticmethod(fake_read))
    monkeypatch.setattr(svc.StreamerService, "find_streamers", staticmethod(fake_find))
    monkeypatch.setattr(svc, "run_db", direct_run_db)
    monkeypatch.setattr(BASKETBALL, "games_on", lambda nba_date: h.games)
    monkeypatch.setattr(svc.waiting_pickups, "days", fake_pending)
    monkeypatch.setattr(svc.AvailabilityService, "today", staticmethod(fake_today))
    monkeypatch.setattr(svc.schedule_service, "get_remaining_game_days",
                        lambda team, current_date=None: h.game_days.get(team, []))
    monkeypatch.setattr(day_plan, "plan", fake_plan)
    monkeypatch.setattr(stream_rank, "swap", fake_swap)
    return h


def read(league=LEAGUE):
    return asyncio.run(svc.DailyActionsService.read(TEAM, league))


def rows(resp):
    return [(a.kind, a.player.player_id, a.counterpart.player_id if a.counterpart else None)
            for a in resp.data.actions]


def eligible(players):
    return {p.player_id: p.ir_eligible for p in svc.planner_players(state(players))}


# ---- the read ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_yahoo_team_gets_a_read_only_answer_without_any_provider_call(harness):
    resp = read(YAHOO)
    assert resp.status == ApiStatus.SUCCESS and resp.message == unavailable_message("daily_actions", "yahoo")
    assert resp.data is not None and resp.data.lineup is None and resp.data.actions == []
    assert (resp.data.can_write, resp.data.write_blocked_reason) == (False, "provider_not_supported")
    assert harness.find_calls == [] and harness.plan_calls == []


@pytest.mark.unit
def test_the_pool_is_the_daily_search_for_this_team(harness):
    harness.board = state(full_board())
    read()
    assert harness.find_calls == [{"fa_count": 100, "exclude_injured": True, "b2b_only": False,
                                   "mode": StreamerMode.DAILY, "target_day": None, "avg_days": 7, "team_id": 21,
                                   "league_now": None}]


@pytest.mark.unit
def test_the_day_is_planned_on_the_engine_with_the_fill_and_ir_on_our_verdicts_ir_first(harness):
    harness.board = state(full_board())
    read()
    [asked] = harness.plan_calls
    assert asked["day"] == date(2026, 10, 20) and asked["verdicts"] is None and asked["holds"] == []
    assert (asked["fill"], asked["ir_first_"], asked["ir"]) == ("verdicts", True, "verdicts")
    assert asked["context"] == {"team_id": 21, "caller": "daily_actions"}


@pytest.mark.unit
def test_a_day_the_engine_can_t_plan_fails_the_request(harness):
    harness.board = state(full_board())
    harness.plan = fantasy_client.unavailable()
    with pytest.raises(ServiceUnavailableError):
        read()


@pytest.mark.unit
def test_a_board_read_failure_fails_the_request(harness):
    harness.board = RuntimeError("espn down")
    with pytest.raises(RuntimeError):
        read()


@pytest.mark.unit
def test_the_board_travels_with_the_rows(harness):
    harness.board = state(full_board(), can_write=False, reason="writes_disabled", version="v9")
    resp = read()
    assert resp.data.lineup.roster_version == "v9" and resp.data.roster_version == "v9"
    assert (resp.data.can_write, resp.data.write_blocked_reason) == (False, "writes_disabled")
    assert resp.data.nba_date == "2026-10-20" and resp.data.scoring_period_id == 1
    assert resp.message == "All set for today"


# ---- fill rows ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_fill_chain_is_one_row_with_the_benched_player_as_counterpart(harness):
    harness.board = state(full_board({8: player(8, "P8", UT, game=False)}))
    harness.plan = planned(start(11, UT), bench(8, UT))
    resp = read()
    assert rows(resp) == [("start", 11, 8)]
    row = resp.data.actions[0]
    assert row.id == "start:11" and row.title == "Start P11"
    assert [(m.player_id, m.role) for m in row.moves] == [(11, "start"), (8, "bench")]
    assert row.detail == "vs LAL · 7:30 PM · UT over P8 (no game today)"
    assert row.game_time_et == "19:30" and row.transaction is None
    assert resp.message == "1 action(s) today"


@pytest.mark.unit
def test_unfilled_bench_players_are_reported_beside_the_rows(harness):
    harness.board = state(full_board({8: player(8, "P8", UT, game=False, locked=True)}))
    harness.plan = planned(unfilled=[Unfilled(11, "P11", BE, "slot_holder_locked"),
                                     Unfilled(12, "P12", BE, "slot_holder_locked")])
    resp = read()
    assert rows(resp) == []
    assert [(u.player_id, u.reason) for u in resp.data.unfilled] == [(11, "slot_holder_locked"), (12, "slot_holder_locked")]


# ---- our verdicts: a starter ruled out before ESPN says so ----------------------------------


def ruled(pid, verdict="out", *, reason="Left Ankle; Sprain", by="espn_injuries", day="2026-10-20"):
    from schemas.availability import Verdict
    return Verdict(nba_player_id=pid * 10, game_date=day, verdict=verdict, decided_by=by, reason=reason,
                   previous_verdict="questionable")


@pytest.mark.unit
def test_a_starter_our_verdict_rules_out_is_a_scratch_row_first(harness):
    harness.board = state(full_board())                       # ESPN lists everyone healthy
    harness.verdicts = [ruled(8)]
    harness.plan = planned(start(11, UT), bench(8, UT, note="OUT"))
    resp = read()

    assert rows(resp) == [("scratch", 11, 8)]
    row = resp.data.actions[0]
    assert (row.id, row.title) == ("scratch:11", "P8 ruled out: start P11")
    assert row.detail == "vs LAL · 7:30 PM · UT · Left Ankle; Sprain, per ESPN's injury list"
    assert [(m.player_id, m.role) for m in row.moves] == [(11, "start"), (8, "bench")]
    assert harness.verdict_calls == [([10, 20, 50, 80, 110, 120, 140], date(2026, 10, 20))]
    assert harness.plan_calls[0]["verdicts"] == {80: ("out", "questionable")}


@pytest.mark.unit
def test_doubtful_is_a_scratch_too_and_a_scratch_leads_the_ir_rows(harness):
    harness.board = state([p for p in full_board({5: player(5, "P5", C, eligible=(C, UT, BE, IR), status="OUT")})
                           if p.player_id != 14])
    harness.verdicts = [ruled(8, "doubtful", reason=None, by="nba_report")]
    harness.plan = planned(start(11, UT), bench(8, UT), ir=[ir_in(5, C)])
    resp = read()
    assert rows(resp) == [("scratch", 11, 8), ("ir_in", 5, None)]
    assert resp.data.actions[0].detail == "vs LAL · 7:30 PM · UT · per the NBA injury report"


@pytest.mark.unit
def test_a_scratch_a_news_claim_decided_names_its_source_in_words(harness):
    # The news reader's claims decide verdicts since 2026-12-11 (decided_by "news_claim").
    harness.board = state(full_board())
    harness.verdicts = [ruled(8, by="news_claim", reason=None)]
    harness.plan = planned(start(11, UT), bench(8, UT))
    assert read().data.actions[0].detail == "vs LAL · 7:30 PM · UT · per a news report"


@pytest.mark.unit
def test_the_plan_hears_only_today_s_verdicts(harness):
    harness.board = state(full_board())
    harness.verdicts = [ruled(5), ruled(1, "questionable"), ruled(2, day="2026-10-21")]
    assert rows(read()) == []
    assert harness.plan_calls[0]["verdicts"] == {50: ("out", "questionable"), 10: ("questionable", "questionable")}


@pytest.mark.unit
def test_verdicts_that_cant_be_read_leave_espns_rows(harness):
    harness.board = state(full_board({8: player(8, "P8", UT, game=False)}))
    harness.verdicts_error = RuntimeError("db down")
    harness.plan = planned(start(11, UT), bench(8, UT))
    assert rows(read()) == [("start", 11, 8)]
    assert harness.plan_calls[0]["verdicts"] is None


# ---- IR rows ---------------------------------------------------------------------------


@pytest.mark.unit
def test_an_out_starter_gets_an_ir_in_row_when_the_seat_is_open(harness):
    harness.board = state([p for p in full_board({5: player(5, "P5", C, eligible=(C, UT, BE, IR), status="OUT")})
                           if p.player_id != 14])
    harness.plan = planned(ir=[ir_in(5, C)])
    resp = read()
    assert rows(resp) == [("ir_in", 5, None)]
    row = resp.data.actions[0]
    assert row.id == "ir_in:5" and row.title == "Move P5 to IR" and row.detail == "OUT · frees C"
    assert [(m.from_slot_id, m.to_slot_id, m.role) for m in row.moves] == [(C, IR, "shift")]


@pytest.mark.unit
def test_a_healthy_ir_player_gets_an_ir_out_row_or_a_blocked_one(harness):
    harness.board = state([p for p in full_board({14: player(14, "P14", IR)}) if p.player_id != 12])
    harness.plan = planned(ir=[ir_out(14)])
    resp = read()
    assert rows(resp) == [("ir_out", 14, None)]
    assert resp.data.actions[0].detail == "Healthy · to BE" and resp.data.actions[0].blocked_reason is None

    harness.board = state(full_board({14: player(14, "P14", IR)}))
    harness.plan = planned(ir=[ir_out(14, None)])
    resp = read()
    row = resp.data.actions[0]
    assert (row.kind, row.blocked_reason, row.moves) == ("ir_out", "roster_full", [])
    assert row.detail == svc.ROSTER_FULL_DETAIL


# ---- the daily swap ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_no_game_player_is_swapped_for_a_free_agent_playing_tonight(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.swap = (99, 12)
    harness.games = [LAL_HOME]
    harness.game_days = {"MIA": [0, 3]}
    resp = read()
    assert rows(resp) == [("add_drop", 99, 12)]
    row = resp.data.actions[0]
    assert row.id == "add_drop:99:12" and row.title == "Drop P12, pick up Kawhi"
    assert row.detail == "P12 has no game today (next plays Fri) · Kawhi plays tonight vs BOS · 7:30 PM · 18.0 vs 20.0"
    assert row.transaction.pickup.player_id == 99 and row.transaction.drop_player_id == 12
    assert row.player.lineup_slot_id is None and row.counterpart.lineup_slot == "BE"
    assert row.game_time_et == "19:30" and row.moves == []
    assert resp.data.streamers_error is None


@pytest.mark.unit
def test_the_swap_is_the_one_priced_on_the_engine(harness):
    """The features service's swap (services/numbers/stream_rank.py) is the row; it hears the team, the
    drop candidates' evidence, the protected players and the ratio."""
    # his rest-of-season price is the board's own (the engine's, read with the board)
    priced = player(12, "P12", BE, game=False, value=18.0, team="MIA").model_copy(update={"live_season": 17.5})
    harness.board = state(full_board({12: priced}))
    harness.pool = pool(pick(99, "Kawhi", value=20.0), pick(98, "Other", value=19.0))
    harness.swap = (98, 12, svc.DropValue(17.5, True))
    resp = read()
    assert rows(resp) == [("add_drop", 98, 12)]
    assert resp.data.actions[0].detail.endswith("17.5 rest of season vs 19.0 avg")
    [kw] = harness.swap_calls
    assert kw["team_id"] == 21 and kw["context"] == {"caller": "daily_actions"}
    assert kw["evidence"].season == {12: 17.5} and kw["ratio"] == svc.STREAMABLE_RATIO
    assert kw["protected"] == frozenset() and kw["ir_eligible"][14] is True


@pytest.mark.unit
def test_a_swap_the_engine_can_t_answer_fails_the_request(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}))
    harness.pool = pool(pick(99, "Kawhi"))
    harness.swap = fantasy_client.unavailable()
    with pytest.raises(ServiceUnavailableError):
        read()


@pytest.mark.unit
def test_copy_says_when_the_drop_has_no_more_games_and_survives_missing_lookups(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.swap = (99, 12)
    harness.game_days = {"MIA": [0]}
    resp = read()
    assert resp.data.actions[0].detail == "P12 has no game today (no more games this week) · Kawhi plays tonight · 18.0 vs 20.0"


@pytest.mark.unit
def test_an_open_seat_means_a_pickup_with_nobody_to_drop(harness):
    harness.board = state([p for p in full_board() if p.player_id != 12])
    harness.pool = pool(pick(99, "Kawhi", value=5.0))
    harness.swap = (99, None)
    resp = read()
    assert rows(resp) == [("add", 99, None)]
    row = resp.data.actions[0]
    assert row.id == "add:99" and row.title == "Pick up Kawhi" and row.detail == "Open roster seat · Kawhi plays tonight · 5.0 avg"
    assert row.transaction.drop_player_id is None
    assert harness.swap_calls[0]["evidence"] is None         # nobody to drop, nothing to weigh


@pytest.mark.unit
def test_with_everyone_on_the_roster_playing_today_there_is_no_drop_to_weigh(harness):
    harness.board = state(full_board())
    harness.pool = pool(pick(99, "Kawhi", value=60.0))
    assert rows(read()) == []
    assert harness.swap_calls[0]["evidence"] is None


@pytest.mark.unit
def test_a_failed_pool_fetch_keeps_the_lineup_rows_and_reports_itself(harness):
    harness.board = state(full_board({8: player(8, "P8", UT, game=False)}))
    harness.pool = RuntimeError("pool down")
    harness.plan = planned(start(11, UT), bench(8, UT))
    resp = read()
    assert rows(resp) == [("start", 11, 8)] and resp.data.streamers_error == "pool down"
    assert harness.swap_calls == []


@pytest.mark.unit
def test_no_matchup_on_the_calendar_is_an_empty_pool_not_an_error(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}))
    harness.pool = NO_POOL
    resp = read()
    assert rows(resp) == [] and resp.data.streamers_error is None and harness.swap_calls == []


@pytest.mark.unit
@pytest.mark.parametrize("board_day", ["2026-10-21", None])
def test_the_swap_needs_the_board_and_the_pool_to_agree_on_the_day(harness, board_day):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}), nba_date=board_day)
    harness.pool = pool(pick(99, "Kawhi"))
    harness.swap = (99, 12)
    resp = read()
    assert rows(resp) == [] and resp.data.streamers_error == "day_mismatch" and harness.swap_calls == []
    assert len(harness.plan_calls) == (0 if board_day is None else 1)   # a board with no day isn't planned


@pytest.mark.unit
def test_the_swap_needs_one_value_scale(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}))
    harness.pool = pool(pick(99, "Kawhi"), value_kind="cat_value")
    harness.swap = (99, 12)
    resp = read()
    assert rows(resp) == [] and resp.data.streamers_error == "value_kind_mismatch" and harness.swap_calls == []


# ---- the league's adds ---------------------------------------------------------------------------

MATCHUP = dict(per="game_day", per_game_day=1, game_days=7, limit=7, matchup_start=OPENING,
               matchup_end=OPENING + timedelta(days=6))


def adds(**kw):
    return AcquisitionState(**{**MATCHUP, **kw})


def swap_board(harness, acq):
    harness.swap = (99, 12)
    return state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}), acquisitions=acq)


@pytest.mark.unit
def test_no_pickup_is_offered_once_the_matchups_adds_are_used(harness):
    harness.board = swap_board(harness, adds(matchup_used=7))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    resp = read()
    assert rows(resp) == [] and resp.data.adds_blocked == "Every add this matchup allows is used (7 of 7)"
    assert harness.swap_calls == []                         # no swap asked for a pickup that can't count
    assert resp.message == "All set for today"


@pytest.mark.unit
def test_an_open_seat_gets_no_pickup_with_no_adds_left_and_the_lineup_rows_stay(harness):
    players = [p for p in full_board({8: player(8, "P8", UT, game=False)}) if p.player_id != 12]
    harness.board = state(players, acquisitions=adds(matchup_used=7))
    harness.pool = pool(pick(99, "Kawhi", value=5.0))
    harness.plan = planned(start(11, UT), bench(8, UT))
    harness.swap = (99, None)
    resp = read()
    assert rows(resp) == [("start", 11, 8)] and resp.data.adds_blocked is not None


@pytest.mark.unit
def test_pickups_still_to_be_made_this_matchup_take_the_last_adds(harness):
    harness.board = swap_board(harness, adds(matchup_used=6))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.pending = [OPENING + timedelta(days=2)]
    resp = read()
    assert rows(resp) == []
    assert resp.data.adds_blocked == "Every add this matchup allows is used (6 of 7), with 1 more scheduled"

    harness.pending = [OPENING + timedelta(days=9)]          # next matchup's: draws on its own adds
    resp = read()
    assert rows(resp) == [("add_drop", 99, 12)] and resp.data.adds_blocked is None


@pytest.mark.unit
def test_a_used_up_season_cap_blocks_the_pickup_too(harness):
    harness.board = swap_board(harness, adds(matchup_used=1, season_limit=40, season_used=40))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    resp = read()
    assert rows(resp) == [] and resp.data.adds_blocked.startswith("Every add the league allows this season is used")


@pytest.mark.unit
def test_no_pickup_for_tonight_once_the_first_game_has_started(harness):
    harness.board = swap_board(harness, adds(matchup_used=1))          # the first tip is at 7 PM ET
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    tip = EASTERN.localize(datetime.combine(OPENING, time(19, 0)))
    harness.now = tip - timedelta(minutes=1)
    assert rows(read()) == [("add_drop", 99, 12)]
    harness.now = tip
    resp = read()
    assert rows(resp) == [] and resp.data.adds_blocked == svc.TIPPED_ADDS

    harness.board = swap_board(harness, adds(matchup_used=7))          # none left: that is why
    assert read().data.adds_blocked == "Every add this matchup allows is used (7 of 7)"


@pytest.mark.unit
def test_no_move_to_ir_for_tonight_once_the_first_game_has_started(harness):
    """It would count from tomorrow, and the seat stays his tonight: the fill can't lean on it either."""
    harness.board = state(full_board())
    tip = EASTERN.localize(datetime.combine(OPENING, time(19, 0)))
    for harness.now in (tip - timedelta(minutes=1), tip):
        read()
    assert [(a["fill"], a["ir_first_"], a["ir"]) for a in harness.plan_calls] == [
        ("verdicts", True, "verdicts"), ("verdicts", False, None)]


@pytest.mark.unit
def test_adds_left_or_no_total_known_keep_the_pickup(harness):
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    for acq in (adds(matchup_used=6), adds(matchup_used=9, limit=None, game_days=None), None):
        harness.board = swap_board(harness, acq)
        resp = read()
        assert rows(resp) == [("add_drop", 99, 12)] and resp.data.adds_blocked is None


@pytest.mark.unit
def test_unreadable_pending_pickups_leave_the_counter_to_decide(harness):
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.pending_error = RuntimeError("db down")
    harness.board = swap_board(harness, adds(matchup_used=6))
    assert rows(read()) == [("add_drop", 99, 12)]
    harness.board = swap_board(harness, adds(matchup_used=7))
    assert read().data.adds_blocked == "Every add this matchup allows is used (7 of 7)"


# ---- the drop candidates and the evidence behind them ---------------------------------------------


@pytest.mark.unit
def test_the_idle_candidates_and_their_season_prices_go_to_the_swap(harness):
    """The evidence is the candidates' rest-of-season prices off the board (the pricing engine's,
    read with it). A candidate it doesn't price has none: no stored average or season projection
    stands in since Rust plan step 7e, so the service never makes him the drop."""
    harness.board = state(full_board({
        11: returning(11, "Tyrese Haliburton"),
        12: player(12, "P12", BE, game=False, value=18.0, team="MIA").model_copy(update={"live_season": 18.0}),
    }))
    harness.pool = pool(pick(99, "Isaiah Hartenstein", value=30.0))
    harness.game_days = {"MIA": [0, 3]}
    harness.swap = (99, 12, svc.DropValue(18.0, True))
    resp = read()
    assert rows(resp) == [("add_drop", 99, 12)]
    assert resp.data.actions[0].detail.endswith(" · 18.0 rest of season vs 30.0 avg")
    assert harness.swap_calls[0]["evidence"] == svc.DropEvidence(season={12: 18.0})


@pytest.mark.unit
def test_a_protected_player_is_neither_sent_as_a_drop_nor_weighed(harness, protect):
    harness.board = state(full_board({
        11: player(11, "P11", BE, game=False, value=8.0).model_copy(update={"live_season": 8.0}),
        12: player(12, "P12", BE, game=False, value=18.0).model_copy(update={"live_season": 18.0}),
    }))
    harness.pool = pool(pick(99, "Kawhi", value=30.0))
    harness.swap = (99, 12)
    protect({21: [11]})
    assert rows(read()) == [("add_drop", 99, 12)]
    assert harness.swap_calls[-1]["protected"] == frozenset({11})
    assert harness.swap_calls[-1]["evidence"].season == {12: 18.0}


@pytest.mark.unit
def test_a_player_a_move_made_drops_is_never_the_suggested_drop(harness, monkeypatch):
    """A pickup made after today's tip drops 11 from tomorrow (services/moves/flagged_drops.py): the drop
    suggestion and the swap read the board that holds him, as the fill does."""
    from services.moves import flagged_drops
    harness.board = state(full_board({
        11: player(11, "P11", BE, game=False, value=8.0).model_copy(update={"live_season": 8.0}),
        12: player(12, "P12", BE, game=False, value=18.0).model_copy(update={"live_season": 18.0}),
    }))
    harness.pool = pool(pick(99, "Victor Wembanyama", value=30.0))
    harness.swap = (99, 12)

    async def held_board(team_id, league_info, state_, **kw):
        return flagged_drops.held(state_, frozenset({11}))

    monkeypatch.setattr(flagged_drops, "held_board", held_board)
    assert rows(read()) == [("add_drop", 99, 12)]
    assert harness.swap_calls[-1]["evidence"].season == {12: 18.0}


# ---- what each figure is: the drop on the season, the pickup on its night -------------------------------


@pytest.mark.unit
def test_a_row_says_what_each_figure_is_once_either_side_is_a_live_price(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.game_days = {"MIA": [0]}
    harness.pool = pool(pick(99, "Kawhi", value=20.0, live=(21.5,), game_days=(0,)))
    harness.swap = (99, 12)
    assert read().data.actions[0].detail.endswith("· 18.0 avg vs 21.5 tonight")      # the drop is not priced
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.swap = (99, 12, svc.DropValue(17.0, True))
    assert read().data.actions[0].detail.endswith("· 17.0 rest of season vs 20.0 avg")   # the pickup is not
    harness.board = state([p for p in full_board() if p.player_id != 12])
    harness.pool = pool(pick(99, "Kawhi", value=20.0, live=(21.5,), game_days=(0,)))
    harness.swap = (99, None)
    assert read().data.actions[0].detail == "Open roster seat · Kawhi plays tonight · 21.5 tonight"
    assert svc.pickup_words(pick(98, value=None)) == "—"


@pytest.mark.unit
def test_the_evidence_carries_the_candidates_season_prices_off_the_board():
    priced = player(11, "Wemby", BE).model_copy(update={"live_season": 31.2})
    unpriced = player(12, "Bench", BE)
    # the rest-of-season price is the board's own (the pricing engine's, read with the board)
    assert svc.drop_evidence([priced, unpriced]) == svc.DropEvidence(season={11: 31.2})


@pytest.mark.unit
def test_a_drop_s_season_prices_off_the_engine_are_soft(monkeypatch):
    from services.numbers import stream_rank

    asked = {}

    async def season_prices(league_info, nba_ids, *, today=None, context=None):
        asked["ids"] = dict(nba_ids)
        return {11: 31.2}

    monkeypatch.setattr(stream_rank, "season_prices", season_prices)
    monkeypatch.setattr("services.leagues.providers.identity.nba_ids_by_espn_id", lambda ids: {i: i * 10 for i in ids})
    monkeypatch.setattr(svc, "run_db", _direct_run_db)
    assert asyncio.run(svc.season_prices(LEAGUE, [12, 11])) == {11: 31.2}
    assert asked["ids"] == {11: 110, 12: 120}

    async def down(*a, **k):
        raise svc_unavailable()

    monkeypatch.setattr(stream_rank, "season_prices", down)
    assert asyncio.run(svc.season_prices(LEAGUE, [11])) == {}


async def _direct_run_db(name, fn, *args, **kwargs):
    return fn(*args, **kwargs)


def svc_unavailable():
    from services.numbers.optimizer_client import unavailable

    return unavailable()


# ---- the rules that stay ours (pure) ---------------------------------------------------------------------------


@pytest.mark.unit
def test_weigh_drop_is_the_season_price_and_a_player_without_one_is_unknown():
    """Since Rust plan step 7e no stored average or season projection stands in for the price."""
    ev = svc.DropEvidence(season={11: 28.4})
    assert svc.weigh_drop(11, 6.0, "engine", ev) == svc.DropValue(28.4, True)
    assert svc.weigh_drop(12, 18.0, "engine", ev) is None              # not priced: never the drop
    assert svc.weigh_drop(13, 0.0, None, ev) is None
    assert [svc.DropValue(28.4, True).words, svc.DropValue(18.0).words] == ["28.4 rest of season", "18.0"]
    assert [svc.DropValue(28.4, True).basis, svc.DropValue(18.0).basis] == [svc.SEASON, svc.AVERAGE]


@pytest.mark.unit
def test_without_evidence_the_board_stands_except_for_a_player_with_no_figure():
    # the engine's per-game figure on a board is his rest-of-season price, so it weighs as one
    assert svc.weigh_drop(11, 6.0, "engine", None) == svc.DropValue(6.0, True)
    assert svc.weigh_drop(11, 0.0, None, None) is None


@pytest.mark.unit
def test_locked_ir_ir_eligible_protected_and_playing_players_are_never_drop_candidates():
    players = full_board({
        11: player(11, "P11", BE, game=False, value=1.0, locked=True),
        12: player(12, "P12", BE, game=False, value=2.0, status="OUT"),        # IR-eligible: an IR row's job
        8: player(8, "P8", UT, game=False, value=3.0, injured=True),
        14: player(14, "P14", IR, game=False, value=0.0, status="OUT"),
    })
    assert svc.drop_candidates(state(players), eligible(players)) == []
    players[3] = player(8, "P8", UT, game=False, value=3.0)
    assert [p.player_id for p in svc.drop_candidates(state(players), eligible(players))] == [8]
    assert svc.drop_candidates(state(players), eligible(players), protected={8}) == []


@pytest.mark.unit
def test_an_empty_ir_seat_is_not_a_seat_for_a_healthy_pickup():
    # Seven seats incl. IR; six players off IR and nobody on IR: ESPN's roster is full.
    players = [p for p in full_board({12: player(12, "P12", BE, game=False, value=10.0)}) if p.player_id != 14]
    assert svc.has_open_seat(state(players)) is False
    # The same six players with one of them on IR: a seat opens.
    players = [p for p in full_board({12: player(12, "P12", BE, game=False, value=10.0)}) if p.player_id != 11]
    assert svc.has_open_seat(state(players)) is True


# ---- order and helpers ---------------------------------------------------------------------------


@pytest.mark.unit
def test_rows_come_in_kind_order_then_by_tip_off(harness):
    harness.board = state(full_board({
        1: player(1, "P1", PG, game=False), 2: player(2, "P2", SG, game=False),
        11: player(11, "P11", BE, tip="22:00"), 12: player(12, "P12", BE, tip="19:30"),
        14: player(14, "P14", IR),                                            # healthy on IR, roster full
    }))
    harness.plan = planned(start(11, PG), bench(1, PG), start(12, SG), bench(2, SG), ir=[ir_out(14, None)])
    resp = read()
    assert [(a.kind, a.player.player_id) for a in resp.data.actions] == [
        ("ir_out", 14), ("start", 12), ("start", 11)]


@pytest.mark.unit
def test_chains_split_on_every_start():
    m = svc.Move
    chain_a = [m(11, BE, UT, role="start"), m(8, UT, BE, role="bench")]
    chain_b = [m(12, BE, PG, role="start"), m(1, PG, SG, role="shift"), m(2, SG, BE, role="bench")]
    assert svc.chains_of(chain_a + chain_b) == [chain_a, chain_b]
    assert svc.chains_of([]) == []
