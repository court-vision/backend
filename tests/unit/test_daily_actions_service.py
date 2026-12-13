"""
services.daily_actions_service without ESPN or Postgres: the board read is a
prebuilt LineupState, the free-agent search a prebuilt StreamerResp (or an
exception), the games lookup and the calendar plain fakes.

Covers the non-ESPN answer, the fill plan grouped into chains, the IR rows, the
daily streamer swap and every guard around it (day, value kind, ratio, who may
be dropped, what a drop candidate is worth when his average rests on no games),
row order, copy and ids. The drop candidates' samples and projections are a fake
too (`harness.sample` / `harness.projected`), as are their rest-of-season prices
off the live projection (`harness.season`) and a free agent's price tonight
(`pick(live=...)`): the drop weighed on the season, the pickup on its own night.
"""

import asyncio
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest

from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.streamer import StreamerData, StreamerMode, StreamerPlayerResp, StreamerResp
from services import daily_actions_service as svc
from services.lineup_editor_service import _slot_name
from services.providers.capabilities import unavailable_message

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


@pytest.fixture
def harness(monkeypatch):
    h = SimpleNamespace(board=None, pool=NO_POOL, find_calls=[], games=[], game_days={},
                        sample={}, projected={}, season={}, evidence_calls=[], evidence_error=None,
                        verdicts=[], verdicts_error=None, verdict_calls=[], pending=[], pending_error=None)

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

    def fake_evidence(league_info, espn_ids):
        h.evidence_calls.append(list(espn_ids))
        if h.evidence_error is not None:
            raise h.evidence_error
        return svc.DropEvidence(games={i: h.sample.get(i, 7) for i in espn_ids},     # a full window unless told
                                projected={i: v for i, v in h.projected.items() if i in espn_ids},
                                season={i: v for i, v in h.season.items() if i in espn_ids})

    monkeypatch.setattr(svc.LineupReadService, "read", staticmethod(fake_read))
    monkeypatch.setattr(svc.StreamerService, "find_streamers", staticmethod(fake_find))
    monkeypatch.setattr(svc, "run_db", direct_run_db)
    monkeypatch.setattr(svc, "_games_on", lambda nba_date: h.games)
    monkeypatch.setattr(svc, "_drop_evidence", fake_evidence)
    monkeypatch.setattr(svc, "_pending_days", fake_pending)
    monkeypatch.setattr(svc.AvailabilityService, "today", staticmethod(fake_today))
    monkeypatch.setattr(svc.schedule_service, "get_remaining_game_days",
                        lambda team, current_date=None: h.game_days.get(team, []))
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
    assert harness.find_calls == []


@pytest.mark.unit
def test_the_pool_is_the_daily_search_for_this_team(harness):
    harness.board = state(full_board())
    read()
    assert harness.find_calls == [{"fa_count": 100, "exclude_injured": True, "b2b_only": False,
                                   "mode": StreamerMode.DAILY, "target_day": None, "avg_days": 7, "team_id": 21}]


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
    resp = read()

    assert rows(resp) == [("scratch", 11, 8)]
    row = resp.data.actions[0]
    assert (row.id, row.title) == ("scratch:11", "P8 ruled out: start P11")
    assert row.detail == "vs LAL · 7:30 PM · UT · Left Ankle; Sprain, per ESPN's injury list"
    assert [(m.player_id, m.role) for m in row.moves] == [(11, "start"), (8, "bench")]
    assert harness.verdict_calls == [([10, 20, 50, 80, 110, 120, 140], date(2026, 10, 20))]


@pytest.mark.unit
def test_doubtful_is_a_scratch_too_and_a_scratch_leads_the_ir_rows(harness):
    harness.board = state([p for p in full_board({5: player(5, "P5", C, eligible=(C, UT, BE, IR), status="OUT")})
                           if p.player_id != 14])
    harness.verdicts = [ruled(8, "doubtful", reason=None, by="nba_report")]
    resp = read()
    assert rows(resp) == [("scratch", 11, 8), ("ir_in", 5, None)]
    assert resp.data.actions[0].detail == "vs LAL · 7:30 PM · UT · per the NBA injury report"


@pytest.mark.unit
def test_a_scratch_a_news_claim_decided_names_its_source_in_words(harness):
    # The news reader's claims decide verdicts since 2026-12-11 (decided_by "news_claim").
    harness.board = state(full_board())
    harness.verdicts = [ruled(8, by="news_claim", reason=None)]
    assert read().data.actions[0].detail == "vs LAL · 7:30 PM · UT · per a news report"


@pytest.mark.unit
def test_ir_stays_on_espns_status_and_other_verdicts_or_days_change_nothing(harness):
    # Ruled out by us at C with no bench player for C: no swap, and no IR move ESPN would refuse
    harness.board = state([p for p in full_board() if p.player_id != 14])
    harness.verdicts = [ruled(5), ruled(1, "questionable"), ruled(2, day="2026-10-21")]
    assert rows(read()) == []


@pytest.mark.unit
def test_verdicts_that_cant_be_read_leave_espns_rows(harness):
    harness.board = state(full_board({8: player(8, "P8", UT, game=False)}))
    harness.verdicts_error = RuntimeError("db down")
    assert rows(read()) == [("start", 11, 8)]


# ---- IR rows ---------------------------------------------------------------------------


@pytest.mark.unit
def test_an_out_starter_gets_an_ir_in_row_when_the_seat_is_open(harness):
    harness.board = state([p for p in full_board({5: player(5, "P5", C, eligible=(C, UT, BE, IR), status="OUT")})
                           if p.player_id != 14])
    resp = read()
    assert rows(resp) == [("ir_in", 5, None)]
    row = resp.data.actions[0]
    assert row.id == "ir_in:5" and row.title == "Move P5 to IR" and row.detail == "OUT · frees C"
    assert [(m.from_slot_id, m.to_slot_id, m.role) for m in row.moves] == [(C, IR, "shift")]


@pytest.mark.unit
def test_a_healthy_ir_player_gets_an_ir_out_row_or_a_blocked_one(harness):
    harness.board = state([p for p in full_board({14: player(14, "P14", IR)}) if p.player_id != 12])
    resp = read()
    assert rows(resp) == [("ir_out", 14, None)]
    assert resp.data.actions[0].detail == "Healthy · to BE" and resp.data.actions[0].blocked_reason is None

    harness.board = state(full_board({14: player(14, "P14", IR)}))
    resp = read()
    row = resp.data.actions[0]
    assert (row.kind, row.blocked_reason, row.moves) == ("ir_out", "roster_full", [])
    assert row.detail == svc.ROSTER_FULL_DETAIL


def out_bench_player(*, ir_full):
    """P11 is OUT with a game tonight, on the bench, and fits SG, where P2 has no game today: the
    fill alone would start him, and IR is open unless `ir_full`."""
    board = full_board({2: player(2, "P2", SG, game=False), 11: player(11, "P11", BE, status="OUT"),
                        12: player(12, "P12", BE, game=False)})
    return state(board if ir_full else [p for p in board if p.player_id != 14])


@pytest.mark.unit
def test_an_out_bench_player_goes_to_ir_and_is_not_also_started_while_ir_has_a_seat(harness):
    harness.board = out_bench_player(ir_full=False)
    resp = read()
    assert rows(resp) == [("ir_in", 11, None)]
    assert resp.data.actions[0].detail == "OUT · frees BE" and resp.data.unfilled == []


@pytest.mark.unit
def test_with_ir_full_the_out_bench_player_starts_over_one_without_a_game(harness):
    harness.board = out_bench_player(ir_full=True)
    resp = read()
    assert rows(resp) == [("start", 11, 2)]
    assert resp.data.actions[0].detail == "vs LAL · 7:30 PM · SG over P2 (no game today)"


@pytest.mark.unit
def test_a_player_our_verdict_clears_starts_instead_of_going_to_ir(harness):
    harness.board = out_bench_player(ir_full=False)            # ESPN still says OUT
    harness.verdicts = [ruled(11, "available", reason=None, by="nba_report")]
    assert rows(read()) == [("start", 11, 2)]


# ---- the daily swap ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a_no_game_player_is_swapped_for_a_free_agent_playing_tonight(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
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
def test_the_swap_is_the_one_priced_on_the_engine(harness, monkeypatch):
    """The features service's swap (services/stream_rank.py) is the row; it hears the team and the
    evidence the backend gathered."""
    from services import stream_rank

    asked = []

    async def fake_swap(state_, pool_, league_info, **kwargs):
        asked.append(kwargs)
        return svc.TransactionSuggestion(pool_.streamers[1], next(p for p in state_.players if p.player_id == 12),
                                         svc.DropValue(17.5, False, True))

    monkeypatch.setattr(stream_rank, "swap", fake_swap)
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.pool = pool(pick(99, "Kawhi", value=20.0), pick(98, "Other", value=19.0))
    harness.season = {12: 17.5}
    resp = read()
    assert rows(resp) == [("add_drop", 98, 12)]
    assert resp.data.actions[0].detail.endswith("17.5 rest of season vs 19.0 avg")
    [kw] = asked
    assert kw["team_id"] == 21 and kw["context"] == {"caller": "daily_actions"}
    assert kw["evidence"].season == {12: 17.5} and kw["ratio"] == svc.STREAMABLE_RATIO


@pytest.mark.unit
def test_copy_says_when_the_drop_has_no_more_games_and_survives_missing_lookups(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.game_days = {"MIA": [0]}
    resp = read()
    assert resp.data.actions[0].detail == "P12 has no game today (no more games this week) · Kawhi plays tonight · 18.0 vs 20.0"


@pytest.mark.unit
def test_an_open_seat_means_a_pickup_with_nobody_to_drop(harness):
    harness.board = state([p for p in full_board() if p.player_id != 12])
    harness.pool = pool(pick(99, "Kawhi", value=5.0))
    resp = read()
    assert rows(resp) == [("add", 99, None)]
    row = resp.data.actions[0]
    assert row.id == "add:99" and row.title == "Pick up Kawhi" and row.detail == "Open roster seat · Kawhi plays tonight · 5.0 avg"
    assert row.transaction.drop_player_id is None
    assert harness.evidence_calls == []                     # nobody to drop, nothing to look up


@pytest.mark.unit
def test_no_swap_when_everyone_on_the_roster_plays_today(harness):
    harness.board = state(full_board())
    harness.pool = pool(pick(99, "Kawhi", value=60.0))
    assert rows(read()) == []


@pytest.mark.unit
def test_a_failed_pool_fetch_keeps_the_lineup_rows_and_reports_itself(harness):
    harness.board = state(full_board({8: player(8, "P8", UT, game=False)}))
    harness.pool = RuntimeError("pool down")
    resp = read()
    assert rows(resp) == [("start", 11, 8)] and resp.data.streamers_error == "pool down"


@pytest.mark.unit
def test_no_matchup_on_the_calendar_is_an_empty_pool_not_an_error(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}))
    harness.pool = NO_POOL
    resp = read()
    assert rows(resp) == [] and resp.data.streamers_error is None


@pytest.mark.unit
@pytest.mark.parametrize("board_day", ["2026-10-21", None])
def test_the_swap_needs_the_board_and_the_pool_to_agree_on_the_day(harness, board_day):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}), nba_date=board_day)
    harness.pool = pool(pick(99, "Kawhi"))
    resp = read()
    assert rows(resp) == [] and resp.data.streamers_error == "day_mismatch"


@pytest.mark.unit
def test_the_swap_needs_one_value_scale(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False)}))
    harness.pool = pool(pick(99, "Kawhi"), value_kind="cat_value")
    resp = read()
    assert rows(resp) == [] and resp.data.streamers_error == "value_kind_mismatch"


# ---- the league's adds ---------------------------------------------------------------------------

MATCHUP = dict(per="game_day", per_game_day=1, game_days=7, limit=7, matchup_start=OPENING,
               matchup_end=OPENING + timedelta(days=6))


def adds(**kw):
    return AcquisitionState(**{**MATCHUP, **kw})


def swap_board(acq):
    return state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}), acquisitions=acq)


@pytest.mark.unit
def test_no_pickup_is_offered_once_the_matchups_adds_are_used(harness):
    harness.board = swap_board(adds(matchup_used=7))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    resp = read()
    assert rows(resp) == [] and resp.data.adds_blocked == "Every add this matchup allows is used (7 of 7)"
    assert harness.evidence_calls == []                     # no drop weighed for a pickup that can't count
    assert resp.message == "All set for today"


@pytest.mark.unit
def test_an_open_seat_gets_no_pickup_with_no_adds_left_and_the_lineup_rows_stay(harness):
    players = [p for p in full_board({8: player(8, "P8", UT, game=False)}) if p.player_id != 12]
    harness.board = state(players, acquisitions=adds(matchup_used=7))
    harness.pool = pool(pick(99, "Kawhi", value=5.0))
    resp = read()
    assert rows(resp) == [("start", 11, 8)] and resp.data.adds_blocked is not None


@pytest.mark.unit
def test_pickups_still_to_be_made_this_matchup_take_the_last_adds(harness):
    harness.board = swap_board(adds(matchup_used=6))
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
    harness.board = swap_board(adds(matchup_used=1, season_limit=40, season_used=40))
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    resp = read()
    assert rows(resp) == [] and resp.data.adds_blocked.startswith("Every add the league allows this season is used")


@pytest.mark.unit
def test_adds_left_or_no_total_known_keep_the_pickup(harness):
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    for acq in (adds(matchup_used=6), adds(matchup_used=9, limit=None, game_days=None), None):
        harness.board = swap_board(acq)
        resp = read()
        assert rows(resp) == [("add_drop", 99, 12)] and resp.data.adds_blocked is None


@pytest.mark.unit
def test_unreadable_pending_pickups_leave_the_counter_to_decide(harness):
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    harness.pending_error = RuntimeError("db down")
    harness.board = swap_board(adds(matchup_used=6))
    assert rows(read()) == [("add_drop", 99, 12)]
    harness.board = swap_board(adds(matchup_used=7))
    assert read().data.adds_blocked == "Every add this matchup allows is used (7 of 7)"


# ---- a drop candidate with no games behind his average ---------------------------------------------


@pytest.mark.unit
def test_a_returning_star_at_0_avg_is_weighed_at_his_projection_and_kept(harness):
    """2026-10-12, dev DB, Lvl. 3 Goblins: "Drop Tyrese Haliburton, pick up Isaiah
    Hartenstein · ... · 0.0 vs 30.0". Haliburton missed all of 2025-26, so before his
    first game this season the board has nothing to average and shows 0.0."""
    harness.board = state(full_board({11: returning(11, "Tyrese Haliburton"),
                                      12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.pool = pool(pick(99, "Isaiah Hartenstein", value=30.0))
    harness.projected = {11: 41.0}
    harness.game_days = {"MIA": [0, 3]}
    resp = read()
    assert rows(resp) == [("add_drop", 99, 12)]
    assert resp.data.actions[0].detail.endswith(" · 18.0 vs 30.0")
    assert harness.evidence_calls == [[11, 12]]             # the idle candidates, nobody else


@pytest.mark.unit
def test_a_returning_player_with_no_projection_either_is_never_the_drop(harness):
    harness.board = state(full_board({11: returning(11, "Tyrese Haliburton")}))
    harness.pool = pool(pick(99, "Isaiah Hartenstein", value=30.0))
    assert rows(read()) == []                               # the only idle player is unknown: no swap

    harness.board = state(full_board({11: returning(11, "Tyrese Haliburton"),
                                      12: player(12, "P12", BE, game=False, value=18.0)}))
    assert rows(read()) == [("add_drop", 99, 12)]


@pytest.mark.unit
def test_a_failed_lookup_keeps_the_board_values_but_never_drops_a_player_at_0_avg(harness):
    harness.board = state(full_board({11: returning(11, "Tyrese Haliburton"),
                                      12: player(12, "P12", BE, game=False, value=18.0)}))
    harness.pool = pool(pick(99, "Isaiah Hartenstein", value=30.0))
    harness.projected = {11: 41.0}
    harness.evidence_error = RuntimeError("db down")
    resp = read()
    assert rows(resp) == [("add_drop", 99, 12)] and resp.data.streamers_error is None


@pytest.mark.unit
def test_a_projected_drop_says_so_and_the_ratio_holds_against_the_projection(harness):
    harness.board = state(full_board({11: returning(11, "Rookie"),
                                      12: player(12, "P12", BE, game=False, value=25.0)}))
    harness.projected = {11: 20.0}
    harness.pool = pool(pick(99, "Kawhi", value=17.0))
    harness.game_days = {"IND": [0, 2]}
    resp = read()
    assert rows(resp) == [("add_drop", 99, 11)]
    assert resp.data.actions[0].detail == ("Rookie has no game today (next plays Thu) · Kawhi plays tonight · "
                                           "20.0 projected vs 17.0")
    harness.pool = pool(pick(99, "Kawhi", value=16.9))     # 0.0 on the board would have let this through
    assert rows(read()) == []


@pytest.mark.unit
def test_two_games_are_too_few_to_call_a_player_the_weakest(harness):
    harness.board = state(full_board({11: player(11, "Slow Start", BE, game=False, value=8.0),
                                      12: player(12, "P12", BE, game=False, value=18.0)}))
    harness.pool = pool(pick(99, "Kawhi", value=30.0))
    harness.sample = {11: 2}
    harness.projected = {11: 35.0}
    assert rows(read()) == [("add_drop", 99, 12)]
    harness.sample = {11: svc.MIN_SAMPLE_GAMES}             # enough games: his own average stands
    assert rows(read()) == [("add_drop", 99, 11)]


# ---- the live prices: the drop on the season, the pickup on its night -------------------------------


@pytest.mark.unit
def test_a_slow_fortnight_does_not_make_a_good_player_the_drop(harness):
    """The Giddey drop: a good player on a cold stretch has the lowest recent average on the
    bench, and the rule used to give him up. His rest-of-season price says otherwise."""
    harness.board = state(full_board({11: player(11, "Cold Star", BE, game=False, value=14.0),
                                      12: player(12, "Bench Guy", BE, game=False, value=19.0, team="MIA")}))
    harness.pool = pool(pick(99, "Streamer", value=20.0, live=(22.0, 21.0)))
    harness.game_days = {"MIA": [0, 3]}
    assert rows(read()) == [("add_drop", 99, 11)]                  # on the averages alone
    harness.season = {11: 33.5, 12: 18.0}
    resp = read()
    assert rows(resp) == [("add_drop", 99, 12)]
    assert resp.data.actions[0].detail == ("Bench Guy has no game today (next plays Fri) · Streamer plays tonight · "
                                           "18.0 rest of season vs 22.0 tonight")


@pytest.mark.unit
def test_nobody_is_dropped_for_a_night_that_does_not_measure_up_to_his_season(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=10.0)}))
    harness.season = {11: 40.0, 12: 30.0}                          # P11 has a game; P12 is the only candidate
    harness.pool = pool(pick(99, "Streamer", value=40.0, live=(25.4, 20.0)))
    assert rows(read()) == []                                      # 25.4 < 0.85 * 30
    harness.pool = pool(pick(99, "Streamer", value=40.0, live=(25.5, 20.0)))
    assert rows(read()) == [("add_drop", 99, 12)]


@pytest.mark.unit
def test_weigh_drop_reads_the_season_price_first_and_the_old_rule_without_one():
    ev = evidence({11: 1, 12: 7}, {11: 35.0}, season={11: 28.4})
    assert svc.weigh_drop(11, 6.0, "rolling", ev) == svc.DropValue(28.4, False, True)
    assert svc.weigh_drop(11, 99.0, "baseline", ev).basis == svc.SEASON
    assert svc.weigh_drop(12, 18.0, "rolling", ev) == svc.DropValue(18.0, False)     # not priced: his average
    assert svc.weigh_drop(13, 0.0, None, ev) is None
    assert [svc.DropValue(28.4, False, True).words, svc.DropValue(35.0, True).words, svc.DropValue(18.0, False).words] == [
        "28.4 rest of season", "35.0 projected", "18.0"]
    assert [svc.DropValue(35.0, True).basis, svc.DropValue(18.0, False).basis] == [svc.PROJECTION, svc.AVERAGE]


@pytest.mark.unit
def test_the_pickup_is_the_free_agent_expected_to_score_the_most_tonight_not_the_first_listed():
    players = full_board({12: player(12, "P12", BE, game=False, value=10.0)})
    streamers = [pick(91, "hot week", value=38.0, live=(19.0,), game_days=(0,)),
                 pick(92, "starter is out tonight", value=15.0, live=(31.0,), game_days=(0,)),
                 pick(93, "unpriced", value=45.0, game_days=(0,)),
                 pick(94, "waivers", status="waivers", value=20.0, live=(50.0,), game_days=(0,))]
    s = suggest(players, streamers, day=0)
    assert s.pickup.player_id == 92 and svc.pickup_value(s.pickup) == 31.0
    assert svc.pickup_words(s.pickup) == "31.0 tonight" and svc.pickup_words(streamers[2]) == "45.0 avg"
    # nobody priced: the search's own order, as before
    assert suggest(players, [pick(95, value=20.0), pick(96, value=44.0)], day=0).pickup.player_id == 95
    # equals: the search's order breaks the tie
    assert suggest(players, [pick(97, live=(20.0,), game_days=(0,)), pick(98, live=(20.0,), game_days=(0,))],
                   day=0).pickup.player_id == 97


@pytest.mark.unit
def test_an_unpriced_free_agent_keeps_the_rule_it_was_when_no_priced_one_is_worth_the_drop():
    players = full_board({12: player(12, "P12", BE, game=False, value=10.0)})
    drop = evidence(season={12: 30.0})                                   # the bar tonight is 25.5
    unpriced = pick(91, "unpriced", value=30.0, game_days=(0,))
    weak = pick(92, "priced, weak", value=28.0, live=(10.0,), game_days=(0,))
    strong = pick(93, "priced, strong", value=12.0, live=(27.0,), game_days=(0,))
    # the first the search lists is unpriced and his average is worth it: offered, as before the prices
    assert suggest(players, [unpriced, weak], day=0, evidence=drop).pickup.player_id == 91
    # a priced one worth the drop still comes first
    assert suggest(players, [unpriced, weak, strong], day=0, evidence=drop).pickup.player_id == 93
    # only the first listed is the old rule's: a priced one that fails is not passed over for a later unpriced one
    assert suggest(players, [weak, unpriced], day=0, evidence=drop) is None
    # and his average has to clear the bar too
    assert suggest(players, [pick(94, "unpriced, weak", value=20.0, game_days=(0,)), weak], day=0, evidence=drop) is None


@pytest.mark.unit
def test_a_back_to_back_counts_both_nights_for_the_choice_and_tonight_alone_for_the_ratio():
    players = full_board({12: player(12, "P12", BE, game=False, value=10.0)})
    one_night = pick(91, "one night", live=(26.0, 24.0), game_days=(2, 5))
    two_nights = pick(92, "back to back", live=(20.0, 19.0, 18.0), game_days=(2, 3, 6))
    assert svc.stream_value(one_night, 2) == 26.0 and svc.stream_value(two_nights, 2) == 39.0
    assert svc.stream_value(two_nights, None) == 20.0 and svc.stream_value(pick(93), 2) is None
    assert suggest(players, [one_night, two_nights], day=2).pickup.player_id == 92
    # the swap itself is still judged on tonight: 20.0 against 0.85 of the drop's season price
    priced = evidence(season={12: 24.0})
    assert suggest(players, [two_nights], day=2, evidence=priced) is None
    assert suggest(players, [two_nights], day=2, evidence=evidence(season={12: 23.5})).pickup.player_id == 92
    # two nights never carry a first one that is not worth the drop: the one-night pickup that is, is offered
    assert suggest(players, [two_nights, one_night], day=2, evidence=priced).pickup.player_id == 91
    assert suggest(players, [two_nights, pick(93, "weak", live=(12.0,), game_days=(2,))], day=2, evidence=priced) is None
    # with room nobody is dropped, so there is no bar to clear and the two nights win
    room = [p for p in players if p.player_id != 12]
    assert suggest(room, [one_night, two_nights], day=2, evidence=priced).pickup.player_id == 92


@pytest.mark.unit
def test_a_row_says_what_each_figure_is_once_either_side_is_a_live_price(harness):
    harness.board = state(full_board({12: player(12, "P12", BE, game=False, value=18.0, team="MIA")}))
    harness.game_days = {"MIA": [0]}
    harness.pool = pool(pick(99, "Kawhi", value=20.0, live=(21.5,), game_days=(0,)))
    assert read().data.actions[0].detail.endswith("· 18.0 avg vs 21.5 tonight")      # the drop is not priced
    harness.season = {12: 17.0}
    harness.pool = pool(pick(99, "Kawhi", value=20.0))
    assert read().data.actions[0].detail.endswith("· 17.0 rest of season vs 20.0 avg")   # the pickup is not
    harness.board = state([p for p in full_board() if p.player_id != 12])
    harness.pool = pool(pick(99, "Kawhi", value=20.0, live=(21.5,), game_days=(0,)))
    assert read().data.actions[0].detail == "Open roster seat · Kawhi plays tonight · 21.5 tonight"


@pytest.mark.unit
def test_the_evidence_carries_the_candidates_season_prices(monkeypatch):
    from services.scoring.resolver import ResolvedScoring

    scoring = ResolvedScoring("points", None, True, {"pts": 1.0})
    seen = {}

    class Found:
        def season_by_espn_id(self):
            return {11: 31.2}

    def prices_soft(scoring_, nba_ids=(), *, espn_ids=(), today=None):
        seen["asked"] = (scoring_, list(espn_ids))
        return Found()

    monkeypatch.setattr(svc.live_price_service, "prices_soft", prices_soft)
    monkeypatch.setattr(svc.EspnService, "_scoring_for", staticmethod(lambda league_info: scoring))
    monkeypatch.setattr(svc.PlayerValueService, "rolling_games_by_espn_id", staticmethod(lambda ids, days: {11: 5}))
    monkeypatch.setattr(svc.PlayerValueService, "projected_value_by_espn_id",
                        staticmethod(lambda scoring_, ids, days: {11: 20.0}))

    ev = svc._drop_evidence(LEAGUE, [11, 12])

    assert ev == svc.DropEvidence(games={11: 5}, projected={11: 20.0}, season={11: 31.2})
    assert seen["asked"] == (scoring, [11, 12])
    monkeypatch.setattr(svc.live_price_service, "prices_soft", lambda *a, **k: None)
    assert svc._drop_evidence(LEAGUE, [11]).season == {}


@pytest.mark.unit
def test_the_days_swap_never_suggests_dropping_a_protected_player(harness, protect):
    harness.board = state(full_board({11: player(11, "P11", BE, game=False, value=8.0),
                                      12: player(12, "P12", BE, game=False, value=18.0)}))
    harness.pool = pool(pick(99, "Kawhi", value=30.0))
    assert rows(read()) == [("add_drop", 99, 11)]
    protect({21: [11]})
    assert rows(read()) == [("add_drop", 99, 12)]
    assert 11 not in harness.evidence_calls[-1]            # nor weighed as one


# ---- suggest_transaction (pure) ---------------------------------------------------------------------------


def suggest(players, streamers, limits=None, **kw):
    return svc.suggest_transaction(state(players, limits=limits), streamers, ir_eligible=eligible(players), **kw)


def evidence(games=None, projected=None, season=None):
    return svc.DropEvidence(games=games or {}, projected=projected or {}, season=season or {})


@pytest.mark.unit
@pytest.mark.parametrize("value, source, games, projected, expected", [
    (15.0, "baseline", None, None, (15.0, False)),          # last season, >= 10 games: a real sample
    (18.0, "rolling", 7, 40.0, (18.0, False)),              # a full window: the board's average
    (18.0, "rolling", 3, None, (18.0, False)),              # MIN_SAMPLE_GAMES is enough
    (6.0, "rolling", 1, 35.0, (35.0, True)),                # one quiet game: the projection
    (30.0, "rolling", 2, 25.0, (30.0, False)),              # two hot games: the higher of the two
    (6.0, "rolling", 2, None, None),                        # too few games and no projection: unknown
    (0.0, None, None, 41.0, (41.0, True)),                  # no games at all: the projection
    (0.0, None, None, None, None),                          # nothing at all: unknown
])
def test_a_drop_candidate_is_worth_his_average_only_on_a_real_sample(value, source, games, projected, expected):
    p = player(11, "P11", BE, game=False, value=value, source=source)
    ev = evidence({11: games} if games is not None else {}, {11: projected} if projected is not None else {})
    assert svc.drop_value(p, ev) == (svc.DropValue(*expected) if expected else None)


@pytest.mark.unit
def test_weigh_drop_is_the_rule_by_id_value_and_source():
    """The what-if projection's drop choice weighs roster players through the same rule, keyed by
    whatever id its evidence is keyed by."""
    ev = evidence({11: 1}, {11: 35.0})
    assert svc.weigh_drop(11, 6.0, "rolling", ev) == svc.DropValue(35.0, True)
    assert svc.weigh_drop(11, 6.0, "baseline", ev) == svc.DropValue(6.0, False)
    assert svc.weigh_drop(12, 0.0, None, ev) is None
    assert svc.weigh_drop(12, 9.0, "provider", None) == svc.DropValue(9.0, False)


@pytest.mark.unit
def test_without_evidence_the_board_stands_except_for_an_empty_average():
    assert svc.drop_value(player(11, "P11", BE, game=False, value=6.0), None) == svc.DropValue(6.0, False)
    assert svc.drop_value(returning(11, "Tyrese Haliburton"), None) is None


@pytest.mark.unit
def test_a_returning_player_with_avg_0_and_no_games_is_not_the_weakest():
    players = full_board({11: returning(11, "Tyrese Haliburton"), 12: player(12, "P12", BE, game=False, value=18.0)})
    s = suggest(players, [pick(99, value=30.0)], evidence=evidence(games={12: 7}, projected={11: 41.0}))
    assert s.drop.player_id == 12 and s.drop_value == svc.DropValue(18.0, False)
    assert suggest(players, [pick(99, value=30.0)]).drop.player_id == 12             # no evidence at all
    alone = full_board({11: returning(11, "Tyrese Haliburton")})
    assert suggest(alone, [pick(99, value=30.0)], evidence=evidence()) is None


@pytest.mark.unit
def test_the_drop_is_the_lowest_value_player_without_a_game():
    players = full_board({11: player(11, "P11", BE, game=False, value=25.0), 12: player(12, "P12", BE, game=False, value=9.0),
                          8: player(8, "P8", UT, game=False, value=30.0)})
    s = suggest(players, [pick(99, value=20.0)])
    assert (s.pickup.player_id, s.drop.player_id) == (99, 12)


@pytest.mark.unit
def test_locked_ir_and_ir_eligible_players_are_never_the_drop():
    players = full_board({
        11: player(11, "P11", BE, game=False, value=1.0, locked=True),
        12: player(12, "P12", BE, game=False, value=2.0, status="OUT"),        # IR-eligible: an IR row's job
        8: player(8, "P8", UT, game=False, value=3.0, injured=True),
        14: player(14, "P14", IR, game=False, value=0.0, status="OUT"),
    })
    assert suggest(players, [pick(99, value=50.0)]) is None
    players[3] = player(8, "P8", UT, game=False, value=3.0)
    assert suggest(players, [pick(99, value=50.0)]).drop.player_id == 8


@pytest.mark.unit
def test_a_protected_player_is_never_the_drop():
    """The roster lock: the swap takes the next weakest, or none when he was the only one."""
    players = full_board({11: player(11, "P11", BE, game=False, value=25.0), 12: player(12, "P12", BE, game=False, value=9.0)})
    assert suggest(players, [pick(99, value=40.0)], protected={12}).drop.player_id == 11
    assert suggest(players, [pick(99, value=40.0)], protected={11, 12}) is None


@pytest.mark.unit
def test_the_pickup_must_be_comparable_to_the_drop():
    players = full_board({12: player(12, "P12", BE, game=False, value=20.0)})
    assert suggest(players, [pick(99, value=17.0)]).pickup.player_id == 99
    assert suggest(players, [pick(99, value=16.9)]) is None
    assert svc.STREAMABLE_RATIO == 0.85


@pytest.mark.unit
def test_the_pickup_is_the_first_free_agent_with_a_value_who_is_not_already_rostered():
    players = full_board({12: player(12, "P12", BE, game=False, value=10.0)})
    streamers = [pick(1, "waivers guy", status="waivers", value=40.0), pick(2, "valueless", value=None),
                 pick(12, "already mine", value=40.0), pick(3, "the one", value=30.0), pick(4, "later", value=35.0)]
    assert suggest(players, streamers).pickup.player_id == 3
    assert suggest(players, []) is None


@pytest.mark.unit
def test_an_open_seat_skips_the_drop_and_the_ratio():
    players = [p for p in full_board({12: player(12, "P12", BE, game=False, value=40.0)}) if p.player_id != 11]
    s = suggest(players, [pick(99, value=5.0)])
    assert s.drop is None and s.pickup.player_id == 99


# ---- order and helpers ---------------------------------------------------------------------------


@pytest.mark.unit
def test_rows_come_in_kind_order_then_by_tip_off(harness):
    board = full_board({
        5: player(5, "P5", C, eligible=(C, UT, BE, IR), status="OUT"),      # ir_in (IR is open once 14 leaves? no: 14 stays)
        1: player(1, "P1", PG, game=False),                                   # start P11 over P1
        2: player(2, "P2", SG, game=False),                                   # start P12 over P2
        11: player(11, "P11", BE, tip="22:00"),
        12: player(12, "P12", BE, tip="19:30"),
        14: player(14, "P14", IR),                                            # healthy on IR, roster full: blocked ir_out
    })
    harness.board = state(board)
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


# ---- seats and position limits ---------------------------------------------------------------------------

PG_ID, C_ID = 1, 5


@pytest.mark.unit
def test_an_empty_ir_seat_is_not_a_seat_for_a_healthy_pickup():
    # Seven seats incl. IR; six players off IR and nobody on IR: ESPN's roster is full.
    players = [p for p in full_board({12: player(12, "P12", BE, game=False, value=10.0)}) if p.player_id != 14]
    assert svc.has_open_seat(state(players)) is False
    assert suggest(players, [pick(99, value=20.0)]).drop.player_id == 12
    # The same six players with one of them on IR: a seat opens.
    players = full_board({12: player(12, "P12", BE, game=False, value=10.0)})
    players = [p for p in players if p.player_id != 11]
    assert svc.has_open_seat(state(players)) is True
    assert suggest(players, [pick(99, value=20.0)]).drop is None


@pytest.mark.unit
def test_a_pickup_at_the_position_limit_is_skipped_for_the_next_one():
    players = [p for p in full_board({1: player(1, "P1", PG, pos=C_ID), 2: player(2, "P2", SG, pos=C_ID),
                                       5: player(5, "P5", C, pos=C_ID), 8: player(8, "P8", UT, pos=C_ID)})
               if p.player_id != 12]                                              # a seat is open
    streamers = [pick(99, "fifth C", pos=C_ID, value=40.0), pick(98, "a guard", pos=PG_ID, value=30.0)]
    assert suggest(players, streamers, limits={"5": 4, "1": -1}).pickup.player_id == 98
    assert suggest(players, streamers).pickup.player_id == 99                    # no limits known
    assert suggest(players, [streamers[0]], limits={"5": 4}) is None


@pytest.mark.unit
def test_a_swap_that_drops_the_same_default_position_still_fits():
    players = full_board({1: player(1, "P1", PG, pos=C_ID), 2: player(2, "P2", SG, pos=C_ID),
                          5: player(5, "P5", C, pos=C_ID), 8: player(8, "P8", UT, pos=C_ID, game=False, value=10.0)})
    s = suggest(players, [pick(99, "fifth C", pos=C_ID, value=20.0)], limits={"5": 4})
    assert (s.pickup.player_id, s.drop.player_id) == (99, 8)
    # ...but not when the drop plays a different default position.
    players = full_board({1: player(1, "P1", PG, pos=C_ID), 2: player(2, "P2", SG, pos=C_ID),
                          5: player(5, "P5", C, pos=C_ID), 8: player(8, "P8", UT, pos=C_ID),
                          12: player(12, "P12", BE, pos=PG_ID, game=False, value=10.0)})
    assert suggest(players, [pick(99, "fifth C", pos=C_ID, value=20.0)], limits={"5": 4}) is None
