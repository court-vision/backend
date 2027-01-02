"""
services.moves.stream_lane_service without ESPN, Postgres or the features service: the board, the pool,
the schedule and the stream planner (`fake_plan`) are fakes, and every repository function is an
in-memory stand-in recording what was written. The pickups' timing rule is the real one
(`scheduled_pickup_service._window_for`) over the fake schedule, so the lane's decision times follow
the pickups' whatever that rule becomes. The Lane object's steps (services/steps/lane_flow.py) run right in
the request, as they do in development with no Restate.

Covers starting a lane (its gates and what is stored), the dry run, a decision's every branch
(switch, keep, waiting on its pickup, before the window, a provider error, the holder gone or
adopted, an expired connection, missed days, the last day, past the end, a plan the service can't
answer), a team's lanes deciding together, the look at its due ones, the user's pause / resume / stop, and
what a settled lane pickup tells the lane.
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.errors import NotFoundError, ProviderAuthError
from cv_core.db.models.nba.games import Game
from schemas.common import ApiStatus, FantasyProvider, LeagueInfo
from schemas.espn import PlayerResp, TeamDataResp
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.stream_lane import StreamLanePlanReq, StreamLaneStartReq, StreamLaneUpdateReq
from services.steps import lane_flow
from services.moves import stream_lane_service as svc
from services.numbers.multi_stream_planner import MultiStreamPlan, Switch
from services.numbers.stream_planner import Stretch
from services.moves.scheduled_pickup_service import et_at

PG, C, UT, BE, IR = 0, 4, 11, 12, 13
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=552315826, team_name="GloatingSoap369", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=1)
TEAM = SimpleNamespace(team_id=21, user_id=11, league_info_json="{}", league_id=None, league=None)
HOLDER, GUARD, FA, FA2, BIG = 1, 2, 10, 11, 3
MON = date(2026, 11, 16)                                     # ESPN day 28; the matchup runs to Sun 11/22 (day 34)
NOON = datetime(2026, 11, 16, 17, 0, tzinfo=timezone.utc)   # Mon noon EST, before the 7 PM tip
TUE = MON + timedelta(days=1)


def tip(d: date) -> datetime:
    return et_at(d, time(19, 0))


def opens(d: date) -> datetime:
    """When a pickup for day `d` can first be made: the executor's own rule over the fake schedule
    (the previous day's first tip-off)."""
    return svc._window_for(d).not_before_at


def lineup_player(pid, name, slot, team, *, eligible, avg=20.0):
    return LineupPlayer(player_id=pid, name=name, team=team, lineup_slot_id=slot, lineup_slot=str(slot),
                        eligible_slot_ids=list(eligible), eligible_slots=[str(s) for s in eligible], avg_points=avg)


def board(players=None, *, period=28, nba_date="2026-11-16", acq="default", can_write=True, reason=None):
    if acq == "default":
        acq = AcquisitionState(per="matchup", limit=4, matchup_period_id=5, matchup_start=MON,
                               matchup_end=date(2026, 11, 22), matchup_used=0, waiver_hours=24)
    if players is None:
        players = [lineup_player(HOLDER, "Holder", UT, "MIA", eligible=(UT, BE), avg=15),
                   lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE), avg=30)]
    return LineupState(provider=FantasyProvider.ESPN, team_name="GloatingSoap369", espn_team_id=1, nba_date=nba_date,
                       scoring_period_id=period, current_scoring_period_id=period, final_scoring_period_id=167,
                       slot_counts={"0": 1, "11": 1, "12": 3, "13": 1}, players=players, can_write=can_write,
                       write_blocked_reason=reason, roster_version="v", fetched_at="now", acquisitions=acq)


def free_agent(pid, name, team, *, avg=25.0, status="free_agent", until=None, positions=("SF", "UT1"), pos=3):
    return PlayerResp(player_id=pid, name=name, avg_points=avg, team=team, valid_positions=list(positions),
                      injured=False, acquisition_status=status, waivers_until=until, default_position_id=pos)


def lane(**kw):
    base = dict(id=7, team_id=21, user_id=11, holder_player_id=HOLDER, holder_name="Holder", holder_team="MIA",
                original_player_id=HOLDER, original_name="Holder", start_period=28, end_period=34,
                end_date=date(2026, 11, 22), status="active", notify="email", next_period=29,
                next_decision_at=tip(MON) - timedelta(minutes=1), attempts=3, reason="in_progress", detail=None,
                projection=None, created_at=NOON, updated_at=NOON, ended_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def run(coro):
    return asyncio.run(coro)


def fake_plan(holders, candidates, rest_by_day, slot_counts, *, adds, day_limits=None, rehold_after=2,
              position_room=None, sport="nba", starts_left=None, context=None):
    """A stand-in for the stream planner on the features service, enough for these scenarios (and
    Dime's, tests/unit/test_ai_fantasy.py): each spot in turn takes, on a day, the free agent worth
    the most that day among those it may add then (waivers cleared, adds and the day's limit left,
    its player not kept, room at his position from then on) who are worth more than its player that
    day and over the days left; a free agent goes to one spot. A day's value is its player's own."""
    n = len(rest_by_day)
    left, used, taken = adds, [0] * n, set()
    spots, switches = [], []
    for k, holder in enumerate(holders):
        now, row = holder, []
        for d in range(n):
            room = (left is None or left > 0) and d not in now.kept and \
                (not day_limits or day_limits[d] is None or used[d] < day_limits[d])
            better = [c for c in candidates if room and c.player_id not in taken and c.available_from <= d
                      and d not in c.no_add and c.eligible & holder.eligible
                      and all(r >= 1 for r in (position_room or {}).get(c.position, [1] * n)[d:])
                      and c.values[d] > now.values[d] and sum(c.values[d:]) > sum(now.values[d:])]
            if better:
                best = max(better, key=lambda c: (c.values[d], sum(c.values[d:])))     # the first of equals
                switches.append(Switch(d, k, now.player_id, best.player_id))
                taken.add(best.player_id)
                used[d] += 1
                left = None if left is None else left - 1
                now = best
            row.append(now)
        spots.append(row)
    marginals = tuple(tuple(p.values[d] for d, p in enumerate(row)) for row in spots)
    stretches = []
    for row, values in zip(spots, marginals):
        runs, start = [], 0
        for d in range(1, n + 1):
            if d == n or row[d] is not row[start]:
                runs.append(Stretch(row[start].player_id, start, d, sum(values[start:d])))
                start = d
        stretches.append(tuple(runs))
    hold_values = tuple(sum(h.values) for h in holders)
    return MultiStreamPlan(holder_ids=tuple(h.player_id for h in holders),
                           spots=tuple(tuple(p.player_id for p in row) for row in spots), stretches=tuple(stretches),
                           day_values=tuple(sum(m[d] for m in marginals) for d in range(n)),
                           value=sum(map(sum, marginals)), hold_value=sum(hold_values), adds=len(switches),
                           switches=tuple(sorted(switches, key=lambda s: (s.day, s.spot))), optimal=True,
                           marginals=marginals, hold_values=hold_values,
                           considered=frozenset(c.player_id for c in candidates if any(c.values)))


@pytest.fixture
def h(monkeypatch):
    # Who plays: the holder (MIA) Mon, Wed, Sat; the free agent (LAL) Tue, Thu; nobody else matters.
    schedule = {MON: {"MIA", "DEN"}, MON + timedelta(1): {"LAL"}, MON + timedelta(2): {"MIA"},
                MON + timedelta(3): {"LAL"}, MON + timedelta(5): {"MIA"}}
    h = SimpleNamespace(board=board(), pool=[free_agent(FA, "Free Agent", "LAL")], reads=0, schedule=schedule,
                        pending=[], open_lanes=[], inserted=[], recorded=[], steps=[], held=True,
                        lane_pending=False, adopted=None, team=(LEAGUE, {}), cancelled=[], cancel_prior="pending",
                        lane_pickups=[], projections=[], lane_pending_ids=set())

    class Adapter:
        def capabilities(self, league_info):
            return SimpleNamespace(transactions=True, lineup_read=True)

        async def read_lineup(self, team_id, league_info, *, fallback_slot_counts=None, **kw):
            h.reads += 1
            if isinstance(h.board, Exception):
                raise h.board
            return h.board

        async def get_free_agents(self, league_info, fa_count, team_id=None):
            return TeamDataResp(status=ApiStatus.SUCCESS, message="ok", data=list(h.pool))

    def days(start, end, base_period, base_date, facts):
        out = []
        for p in range(start, end + 1):
            d = base_date + timedelta(days=p - base_period)
            teams = frozenset(h.schedule.get(d, set()))
            out.append(svc.LaneDay(p, d, teams, tip(d) if teams else None))
        return out

    def first_tip(d):
        return time(19, 0) if h.schedule.get(d) else None

    def record(lane_id, attempts, now, lane_fields, events, pickup):
        h.recorded.append(SimpleNamespace(lane_id=lane_id, attempts=attempts, fields=lane_fields, events=events,
                                          pickup=pickup))
        return svc.Recorded(pickup_id=501 if pickup else None) if h.held else None

    def step(lane_id, attempts, now, lane_fields, event=None):
        h.steps.append(SimpleNamespace(lane_id=lane_id, attempts=attempts, fields=lane_fields, event=event))
        return h.held

    def insert(lane_fields, event_fields, others=()):
        h.inserted.append((lane_fields, event_fields))
        h.projections.extend(others)
        return SimpleNamespace(team_id=21, user_id=11, ended_at=None, reason=None, detail=None,
                               **{k: v for k, v in lane_fields.items() if k not in ("user", "team")})

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def direct_run_cpu(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def cancel(team_id, pickup_id, now):
        h.cancelled.append(pickup_id)
        return h.cancel_prior, SimpleNamespace(id=pickup_id, status="cancelled")

    monkeypatch.setattr(svc, "run_db", direct_run_db)
    monkeypatch.setattr(svc, "run_cpu", direct_run_cpu)
    monkeypatch.setattr(svc.optimizer_client, "answer_plan", fake_plan)
    monkeypatch.setattr(svc, "get_provider_adapter", lambda provider: Adapter())
    monkeypatch.setattr(svc, "_load_team_for_job", lambda team_id, user_id: h.team)
    monkeypatch.setattr(svc, "_roster_slots", lambda team: {})
    monkeypatch.setattr(svc, "_days", days)
    monkeypatch.setattr(Game, "get_earliest_game_time_on_date", staticmethod(first_tip))
    monkeypatch.setattr(svc, "_pending_pickups", lambda team_id: list(h.pending))
    monkeypatch.setattr(svc, "_open_lanes", lambda team_id: list(h.open_lanes))
    monkeypatch.setattr(svc, "_next_lane_id", lambda: 7)
    monkeypatch.setattr(lane_flow, "run_db", direct_run_db)
    monkeypatch.setattr(lane_flow, "_asked", lambda team_id, player_id: (0, False))
    monkeypatch.setattr(lane_flow, "_insert_lane", insert)
    monkeypatch.setattr(lane_flow, "_lane_timers", lambda team_id, now: (None, []))
    monkeypatch.setattr(svc.settings, "restate_ingress_url", None)
    monkeypatch.setattr(svc, "_record_decision", record)
    monkeypatch.setattr(svc, "_lane_step", step)
    monkeypatch.setattr(svc, "_lane_has_pending", lambda lane_id: h.lane_pending or lane_id in h.lane_pending_ids)
    monkeypatch.setattr(svc, "_adopt_executed", lambda lane_id, holder_id, on_board: h.adopted)
    monkeypatch.setattr(svc, "_lane_pickups", lambda lane_id: list(h.lane_pickups))
    monkeypatch.setattr(svc, "_cancel_pickup", cancel)
    monkeypatch.setattr(svc.BASKETBALL, "player_ids", lambda ids: {})
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    return h


def decide(h, lane_row, now):
    """One lane's run: what its team's run tells the user about it."""
    notices = run(svc.StreamLaneService._decide_team([lane_row], now))
    assert len(notices) <= 1
    return notices[0] if notices else None


# ---- starting ---------------------------------------------------------------------------------


@pytest.mark.unit
def test_start_stores_the_lane_its_projection_and_its_first_decision(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    resp = run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER, notify="desk")))
    fields, event = h.inserted[0]
    assert (fields["start_period"], fields["end_period"], fields["next_period"]) == (28, 34, 28)
    assert fields["notify"] == "desk" and fields["holder_player_id"] == HOLDER and event["action"] == "started"
    # Today's add still counts (before the tip); the holder plays today, the free agent tomorrow.
    days = fields["projection"]["days"]
    assert [d["player"]["player_id"] for d in days][:3] == [HOLDER, FA, FA]
    # The first decision is today's: its window (yesterday's tip) has passed, so it's due at once.
    assert fields["next_decision_at"] <= NOON
    assert resp.data.projection.gain > 0 and "Holder" in resp.message


@pytest.mark.unit
def test_after_todays_tip_the_lane_starts_tomorrow(h, monkeypatch):
    late = tip(MON) + timedelta(minutes=5)
    monkeypatch.setattr(svc, "datetime", _clock(late))
    run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    fields, _ = h.inserted[0]
    assert fields["start_period"] == fields["next_period"] == 29
    # Tuesday's decision is made when a pickup for it can first be made, at Monday's first tip-off: due at once.
    assert fields["next_decision_at"] == opens(TUE) <= late


@pytest.mark.unit
@pytest.mark.parametrize("arrange, error, reason", [
    (lambda h: setattr(h, "open_lanes", [lane(id=5, status="paused")]), svc.StreamLaneExists, None),
    (lambda h: setattr(h, "open_lanes", [lane(id=i, holder_player_id=100 + i) for i in range(svc.MAX_LANES)]),
     svc.StreamLaneLimit, None),
    (lambda h: h.pending.append(svc.PendingPickup(1, 30, MON, 99, HOLDER)), svc.StreamLaneInvalid, "scheduled_out"),
    (lambda h: setattr(h, "board", board(acq=None)), svc.StreamLaneInvalid, "no_matchup_end"),
    (lambda h: setattr(h, "board", board(acq=AcquisitionState(per="game_day", per_game_day=1, matchup_end=MON, waiver_hours=24))),
     None, None),
])
def test_start_refuses(h, monkeypatch, arrange, error, reason):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    arrange(h)
    if error is None:     # a matchup that ends today, before the tip: today is still open
        run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
        assert h.inserted[0][0]["end_period"] == 28
        return
    with pytest.raises(error) as exc:
        run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    if reason:
        assert exc.value.data["reason"] == reason
    assert not h.inserted


@pytest.mark.unit
def test_the_spot_must_be_an_active_players(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    h.board = board([lineup_player(HOLDER, "Holder", IR, "MIA", eligible=(UT, IR))])
    for pid, reason in ((HOLDER, "on_ir"), (99, "not_on_roster")):
        with pytest.raises(svc.StreamLaneInvalid) as exc:
            run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=pid)))
        assert exc.value.data["reason"] == reason


@pytest.mark.unit
def test_a_matchup_with_no_open_day_left(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(tip(MON) + timedelta(hours=1)))
    h.board = board(acq=AcquisitionState(per="matchup", limit=4, matchup_end=MON, waiver_hours=24))
    with pytest.raises(svc.StreamLaneInvalid) as exc:
        run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER)))
    assert exc.value.data["reason"] == "matchup_over"


@pytest.mark.unit
def test_writes_off_refuse_a_start_but_not_a_dry_run(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    with pytest.raises(svc.RosterWriteDisabled):
        run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    resp = run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER)))
    assert resp.data.start_period == 28 and resp.data.first_decision_at == NOON


# ---- a decision -------------------------------------------------------------------------------


def tuesday(h):
    """The rollover into Tuesday: Tuesday's decision, due since Monday's first tip-off, is made now."""
    h.board = board(period=29, nba_date=TUE.isoformat())
    return svc.rollover_at(TUE)


@pytest.mark.unit
def test_a_switch_schedules_the_pickup_and_the_next_decision(h):
    """The holder sits Tuesday and the free agent plays it."""
    now = tuesday(h)
    notice = decide(h, lane(), now)
    assert notice is None
    rec = h.recorded[0]
    assert (rec.lane_id, rec.attempts) == (7, 3)
    pk = rec.pickup
    assert (pk["add_player_id"], pk["drop_player_id"], pk["scoring_period_id"], pk["lane_id"]) == (FA, HOLDER, 29, 7)
    assert pk["nba_date"] == TUE and pk["deadline_at"] == tip(TUE)
    assert pk["not_before_at"] <= now
    (event,) = rec.events
    assert event["action"] == "switch" and (event["add_player_id"], event["drop_player_id"]) == (FA, HOLDER)
    # The next decision is Wednesday's, made at Tuesday's first tip-off (whoever is dropped then plays Tuesday out).
    assert rec.fields["next_period"] == 30
    assert rec.fields["next_decision_at"] == opens(TUE + timedelta(days=1))
    assert rec.fields["projection"]["days"][0]["player"]["player_id"] == FA


@pytest.mark.unit
def test_a_paused_lanes_holder_off_the_roster_is_not_picked_up(h):
    """The free agent is another lane's holder, dropped while it was paused: he stays that lane's."""
    h.open_lanes = [lane(), lane(id=8, status="paused", holder_player_id=FA, holder_name="Free Agent")]
    decide(h, lane(), tuesday(h))
    (rec,) = h.recorded
    assert rec.pickup is None and [e["action"] for e in rec.events] == ["keep"]


@pytest.mark.unit
def test_a_paused_lanes_holder_a_pickup_brings_back_is_the_rosters_from_its_day(h, monkeypatch):
    """The user scheduled the dropped holder's return for Tuesday, for the guard: the plan finds his
    values there, and still can't take him."""
    h.open_lanes = [lane(), lane(id=8, status="paused", holder_player_id=FA, holder_name="Free Agent")]
    h.pending = [svc.PendingPickup(90, 29, TUE, FA, GUARD)]
    pools, real = [], svc.lane_problem

    def lane_problem(board_, holder_ids, pool, *args):
        pools.append({f.player_id for f in pool})
        return real(board_, holder_ids, pool, *args)

    monkeypatch.setattr(svc, "lane_problem", lane_problem)
    decide(h, lane(), tuesday(h))
    assert pools == [{FA}]
    (rec,) = h.recorded
    assert rec.pickup is None and [e["action"] for e in rec.events] == ["keep"]


@pytest.mark.unit
def test_a_keep_records_the_day_and_moves_on(h):
    h.pool = []
    decide(h, lane(), tuesday(h))
    rec = h.recorded[0]
    assert rec.pickup is None and [e["action"] for e in rec.events] == ["keep"]
    assert rec.fields["next_period"] == 30


def unanswered(*args, **kwargs):
    raise svc.optimizer_client.unavailable()


@pytest.mark.unit
def test_a_day_the_planner_can_t_answer_is_decided_on_the_next_run(h, monkeypatch):
    """No plan, no move: nothing is scheduled, and the lane waits for its next run."""
    monkeypatch.setattr(svc.optimizer_client, "answer_plan", unanswered)
    assert decide(h, lane(), tuesday(h)) is None
    assert h.recorded == [] and [(s.lane_id, s.fields["reason"]) for s in h.steps] == [(7, "pricing_unavailable")]


@pytest.mark.unit
def test_a_dry_run_the_planner_can_t_answer_is_an_error(h, monkeypatch):
    from cv_core.errors import ServiceUnavailableError
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    monkeypatch.setattr(svc.optimizer_client, "answer_plan", unanswered)
    with pytest.raises(ServiceUnavailableError) as err:
        run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER)))
    assert err.value.error_code == "PRICING_UNAVAILABLE" and h.inserted == []


@pytest.mark.unit
def test_the_decision_says_how_it_compares_with_the_projection(h):
    shown = {"days": [{"scoring_period_id": 29, "player": {"player_id": FA2, "name": "Gone", "team": "LAL"}}]}
    decide(h, lane(projection=shown), tuesday(h))
    event = h.recorded[0].events[0]
    assert (event["projected_player_id"], event["projected_name"], event["reason"]) == (FA2, "Gone", "projected_gone")


@pytest.mark.unit
def test_while_its_last_pickup_is_pending_the_decision_waits_without_reading(h):
    h.lane_pending = True
    now = tip(MON)
    decide(h, lane(), now)
    assert h.reads == 0 and not h.recorded
    assert h.steps[0].fields["next_decision_at"] == now + svc.PICKUP_WAIT and h.steps[0].attempts == 3


@pytest.mark.unit
def test_before_the_window_opens_the_decision_waits_for_it(h):
    """Run a minute before Monday's first tip-off for Tuesday: a pickup for Tuesday can't go before that tip."""
    now = tip(MON) - timedelta(minutes=1)
    decide(h, lane(next_period=29), now)
    assert not h.recorded and h.steps[0].fields["reason"] == "window_not_open"
    assert h.steps[0].fields["next_decision_at"] == opens(TUE)


@pytest.mark.unit
def test_a_provider_error_waits_and_an_expired_connection_pauses(h):
    h.board = RuntimeError("ESPN 503")
    decide(h, lane(), tip(MON))
    assert h.steps[0].fields["reason"] == "provider_error"
    h.board = ProviderAuthError("espn", "expired")
    notice = decide(h, lane(), tip(MON))
    assert h.recorded[-1].fields["status"] == "paused" and notice.action == "paused" and notice.reason == "auth_expired"


@pytest.mark.unit
def test_a_holder_who_left_the_roster_pauses_the_lane(h):
    h.board = board([lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE))])
    notice = decide(h, lane(), tip(MON))
    rec = h.recorded[0]
    assert rec.fields["status"] == "paused" and rec.events[-1]["action"] == "paused"
    assert (notice.action, notice.reason, notice.holder.player_id, notice.notify) == ("paused", "holder_gone", HOLDER, "email")


@pytest.mark.unit
def test_a_holder_replaced_by_the_lanes_own_pickup_is_adopted(h):
    """The settle that should have moved the holder didn't land: the lane's executed pickup says who it is."""
    h.board = board([lineup_player(FA2, "New", UT, "LAL", eligible=(UT, BE)),
                     lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE))])
    h.adopted = SimpleNamespace(add_player_id=FA2)
    decide(h, lane(), opens(TUE))
    rec = h.recorded[0]
    assert rec.fields["holder_player_id"] == FA2 and rec.fields["holder_name"] == "New"


@pytest.mark.unit
def test_days_that_passed_without_a_decision_are_told_and_the_lane_carries_on(h):
    """The tick was down from Monday morning to Tuesday 8 PM: Tuesday has gone, Wednesday is next."""
    tue = MON + timedelta(days=1)
    h.board = board(period=29, nba_date=tue.isoformat())
    now = tip(tue) + timedelta(hours=1)
    notice = decide(h, lane(next_period=29), now)
    rec = h.recorded[0]
    assert rec.events[0]["action"] == "blocked" and rec.events[0]["reason"] == "missed"
    assert (notice.action, notice.reason, notice.scoring_period_id) == ("blocked", "missed", 29)
    assert notice.ended is False
    assert rec.events[1]["scoring_period_id"] == 30 and rec.fields["next_period"] == 31


@pytest.mark.unit
def test_days_missed_up_to_the_matchups_end_end_the_lane_and_its_notice_says_so(h):
    """The tick was down through the matchup's last day: the word about the missed day says the lane is over."""
    tue = MON + timedelta(days=1)
    h.board = board(period=29, nba_date=tue.isoformat())
    notice = decide(h, lane(next_period=29, end_period=29), tip(tue) + timedelta(hours=1))
    rec = h.recorded[0]
    assert rec.fields["status"] == "ended" and rec.fields["reason"] == "matchup_over"
    assert (notice.action, notice.reason, notice.ended) == ("blocked", "missed", True)


@pytest.mark.unit
def test_after_missed_days_the_next_decision_still_waits_for_its_window(h):
    """As above, but the holder played Tuesday: Wednesday's window (Tuesday's first tip-off) has opened all the
    same, so the decision is made now and its pickup is due now — never one waiting hours on an early choice."""
    h.schedule[TUE] = {"LAL", "MIA"}
    h.board = board(period=29, nba_date=TUE.isoformat())
    now = tip(TUE) + timedelta(hours=1)
    notice = decide(h, lane(next_period=29), now)
    rec = h.recorded[0]
    assert (rec.events[0]["action"], rec.events[0]["reason"], notice.reason) == ("blocked", "missed", "missed")
    assert rec.events[1]["scoring_period_id"] == 30 and rec.fields["next_period"] == 31
    assert rec.pickup is None or rec.pickup["not_before_at"] <= now


@pytest.mark.unit
def test_the_last_days_decision_ends_the_lane_at_its_tip(h):
    sat = MON + timedelta(days=5)
    h.board = board(period=32, nba_date=(sat - timedelta(days=1)).isoformat())
    decide(h, lane(next_period=33, end_period=33, next_decision_at=tip(sat - timedelta(days=1))),
           tip(sat - timedelta(days=1)))
    rec = h.recorded[0]
    assert rec.fields["next_period"] == 34 and rec.fields["next_decision_at"] == tip(sat)
    h.recorded.clear()
    reads = h.reads
    decide(h, lane(next_period=34, end_period=33), tip(sat))
    rec = h.recorded[0]
    assert rec.fields["status"] == "ended" and rec.fields["reason"] == "matchup_over" and h.reads == reads


@pytest.mark.unit
def test_a_lane_whose_team_is_gone_ends(h):
    def gone(team_id, user_id):
        raise NotFoundError("TEAM_NOT_FOUND", "gone")
    svc_load = svc._load_team_for_job
    try:
        svc._load_team_for_job = gone
        assert decide(h, lane(), tip(MON)) is None
    finally:
        svc._load_team_for_job = svc_load
    assert h.recorded[0].fields["status"] == "ended" and h.recorded[0].fields["reason"] == "team_not_found"


@pytest.mark.unit
def test_a_decision_that_lost_its_claim_tells_nobody(h):
    h.held = False
    h.board = board([lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE))])
    assert decide(h, lane(), tip(MON)) is None


@pytest.mark.unit
def test_a_look_that_breaks_puts_the_teams_lanes_off(h, monkeypatch):
    claimed = [lane(id=1), lane(id=2)]
    monkeypatch.setattr(svc, "_claim_due_lanes", lambda now, team_id: claimed if team_id == 21 else [])

    async def boom(lanes, now):
        raise RuntimeError("bad row")
    monkeypatch.setattr(svc.StreamLaneService, "_decide_team", staticmethod(boom))
    assert run(svc.StreamLaneService.decide_due(tip(MON), 21)) == []
    assert [(s.lane_id, s.fields["reason"]) for s in h.steps] == [(1, "error"), (2, "error")]


@pytest.mark.unit
def test_a_look_decides_what_it_claims_and_returns_what_the_owner_hears(h, monkeypatch):
    monkeypatch.setattr(svc, "_claim_due_lanes", lambda now, team_id: [lane(id=2)] if team_id == 21 else [])
    h.board = board([lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE))])
    notices = run(svc.StreamLaneService.decide_due(tip(MON), 21))
    assert [n.lane_id for n in notices] == [2]       # its holder is gone: paused, and told
    assert run(svc.StreamLaneService.decide_due(tip(MON), 22)) == []


# ---- a team's lanes, together -------------------------------------------------------------------


def two_spots(h, *, used=3):
    """The holder (UT) and a big (C), both MIA, both streamed; the league leaves 4 - `used` adds. Two LAL
    free agents play Tuesday and Thursday: one fills UT, the other C."""
    h.board = board([lineup_player(HOLDER, "Holder", UT, "MIA", eligible=(UT, BE), avg=15),
                     lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE), avg=30),
                     lineup_player(BIG, "Big", C, "MIA", eligible=(C, UT, BE), avg=15)],
                    period=29, nba_date=TUE.isoformat(),
                    acq=AcquisitionState(per="matchup", limit=4, matchup_period_id=5, matchup_start=MON,
                                         matchup_end=date(2026, 11, 22), matchup_used=used, waiver_hours=24))
    h.board = h.board.model_copy(update={"slot_counts": {"0": 1, "4": 1, "11": 1, "12": 3, "13": 1}})
    h.pool = [free_agent(FA, "Free Agent", "LAL"), free_agent(FA2, "Free Big", "LAL", positions=("C", "UT1"), pos=5)]
    return svc.rollover_at(TUE), [lane(), lane(id=8, holder_player_id=BIG, holder_name="Big", original_player_id=BIG,
                                           original_name="Big")]


@pytest.mark.unit
def test_lanes_deciding_a_day_share_the_adds_left(h):
    """One add for two spots that would each take a free agent: the plan spends it once."""
    now, lanes = two_spots(h, used=3)
    assert run(svc.StreamLaneService._decide_team(lanes, now)) == []
    assert [r.lane_id for r in h.recorded] == [7, 8]
    pickups = [r.pickup for r in h.recorded if r.pickup]
    assert len(pickups) == 1
    keep = next(r for r in h.recorded if r.pickup is None)
    assert [e["action"] for e in keep.events] == ["keep"]
    for r in h.recorded:
        proj = r.fields["projection"]
        assert proj["lanes"] == 2 and proj["adds_left"] == 1 and r.fields["next_period"] == 30
    assert sum(r.fields["projection"]["adds"] for r in h.recorded) == 1


@pytest.mark.unit
def test_lanes_with_adds_to_spare_each_take_a_different_free_agent(h):
    now, lanes = two_spots(h, used=2)
    run(svc.StreamLaneService._decide_team(lanes, now))
    pickups = {r.lane_id: r.pickup for r in h.recorded}
    assert (pickups[7]["drop_player_id"], pickups[8]["drop_player_id"]) == (HOLDER, BIG)
    assert {pickups[7]["add_player_id"], pickups[8]["add_player_id"]} == {FA, FA2}
    assert all(p["lane_id"] == lane_id and p["scoring_period_id"] == 29 for lane_id, p in pickups.items())


@pytest.mark.unit
def test_a_lane_waiting_on_its_pickup_leaves_the_others_to_decide(h):
    now, lanes = two_spots(h, used=2)
    h.lane_pending_ids = {8}
    run(svc.StreamLaneService._decide_team(lanes, now))
    assert [s.lane_id for s in h.steps] == [8] and h.steps[0].fields["reason"] == "pickup_pending"
    (rec,) = h.recorded
    assert rec.lane_id == 7 and rec.fields["projection"]["lanes"] == 1


@pytest.mark.unit
def test_a_day_that_fails_leaves_the_teams_other_days_to_decide(h, monkeypatch):
    now, (first, second) = two_spots(h, used=2)
    second.next_period = 30                              # decides Wednesday: a group of its own
    real = svc.StreamLaneService._decide_together

    async def boom_then_real(group, period, *args):
        if period == 29:
            raise RuntimeError("bad day")
        return await real(group, period, *args)
    monkeypatch.setattr(svc.StreamLaneService, "_decide_together", staticmethod(boom_then_real))
    assert run(svc.StreamLaneService._decide_team([first, second], now)) == []
    assert [(s.lane_id, s.fields["reason"]) for s in h.steps] == [(7, "error"), (8, "window_not_open")]


@pytest.mark.unit
def test_a_lane_started_beside_one_deciding_the_same_day_is_planned_with_it(h, monkeypatch):
    now, _ = two_spots(h, used=2)
    monkeypatch.setattr(svc, "datetime", _clock(now))
    other = lane(id=5, holder_player_id=BIG, holder_name="Big", next_period=29, attempts=2, reason=None)
    h.open_lanes = [other]
    plan = run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER))).data
    assert plan.projection.lanes == 2 and [o.lane_id for o in plan.others] == [5]
    assert plan.others[0].holder.player_id == BIG and plan.others[0].projection.lanes == 2
    run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    fields, _ = h.inserted[0]
    assert fields["projection"]["lanes"] == 2
    ((lane_id, attempts, projection),) = h.projections
    assert (lane_id, attempts, projection["lanes"]) == (5, 2, 2)


@pytest.mark.unit
def test_a_lane_whose_decision_is_running_is_not_planned_with(h, monkeypatch):
    """Its decision writes its own projection, under the claim a start would fence on: the start
    plans alone and leaves it be."""
    now, _ = two_spots(h, used=2)
    monkeypatch.setattr(svc, "datetime", _clock(now))
    h.open_lanes = [lane(id=5, holder_player_id=BIG, holder_name="Big", next_period=29, reason="in_progress")]
    run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    assert h.inserted[0][0]["projection"]["lanes"] == 1 and h.projections == []


@pytest.mark.unit
def test_a_lane_that_has_decided_the_day_is_roster_for_a_new_one(h, monkeypatch):
    now, _ = two_spots(h, used=2)
    monkeypatch.setattr(svc, "datetime", _clock(now))
    h.open_lanes = [lane(id=5, holder_player_id=BIG, holder_name="Big", next_period=30)]
    run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    assert h.inserted[0][0]["projection"]["lanes"] == 1 and h.projections == []


@pytest.mark.unit
def test_a_spot_streamed_already_or_a_full_team_refuses_the_dry_run_too(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    h.open_lanes = [lane(id=5)]
    with pytest.raises(svc.StreamLaneExists):
        run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER)))
    h.open_lanes = [lane(id=i, holder_player_id=100 + i) for i in range(svc.MAX_LANES)]
    with pytest.raises(svc.StreamLaneLimit):
        run(svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER)))


@pytest.mark.unit
def test_a_league_with_longer_waivers_can_stream(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    h.board = board(acq=AcquisitionState(per="matchup", limit=4, matchup_end=date(2026, 11, 22), waiver_hours=48))
    run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER)))
    assert h.inserted[0][0]["projection"]["rehold_after"] == 3


# ---- the user's changes --------------------------------------------------------------------------


def _team_lane(h, monkeypatch, row):
    for module in (svc, lane_flow):
        monkeypatch.setattr(module, "_team_lane", lambda team_id, lane_id: row if lane_id == row.id else None)


@pytest.mark.unit
def test_pause_and_notify(h, monkeypatch):
    _team_lane(h, monkeypatch, lane(reason=None))
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="paused", notify="desk")))
    step = h.steps[0]
    assert step.attempts is None and step.fields["status"] == "paused" and step.fields["notify"] == "desk"
    assert step.event["action"] == "paused"
    # One that isn't stored yet: a pause goes in line behind it, and the flow says when there is no such lane
    with pytest.raises(NotFoundError, match="^Stream lane not found$"):
        run(svc.StreamLaneService.update(TEAM, LEAGUE, 8, StreamLaneUpdateReq(status="paused")))
    for change in (dict(status="active"), dict(notify="desk")):
        with pytest.raises(NotFoundError, match="may still be being saved"):
            run(svc.StreamLaneService.update(TEAM, LEAGUE, 8, StreamLaneUpdateReq(**change)))


@pytest.mark.unit
def test_a_pause_goes_out_also_when_the_lane_reads_paused(h, monkeypatch):
    """A resume that Restate has may not be in the row yet: a pause that is left out would be undone by it."""
    row, sent = lane(status="paused"), []
    _team_lane(h, monkeypatch, row)

    async def update(team_id, req, lane):
        sent.append((req.status, req.notify))
        return svc.lane_schema(lane)
    monkeypatch.setattr(lane_flow, "update", update)
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="paused")))
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(notify=row.notify)))
    assert sent == [("paused", None), (None, row.notify)]


@pytest.mark.unit
def test_pause_cancels_the_lanes_pickup_and_its_day_is_decided_again_on_resume(h, monkeypatch):
    """Tuesday's switch is scheduled (the lane has moved on to Wednesday): pausing takes it back off ESPN's way."""
    _team_lane(h, monkeypatch, lane(reason=None, next_period=30))
    h.lane_pickups = [SimpleNamespace(id=501, scoring_period_id=29)]
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="paused")))
    # Before the pause lands, and once more after it, for a decision that landed in between.
    assert h.cancelled == [501, 501]
    step = h.steps[0]
    assert step.fields["status"] == "paused" and step.fields["next_period"] == 29
    assert step.event["scoring_period_id"] == 29


@pytest.mark.unit
def test_pause_waits_while_the_lanes_pickup_is_being_made(h, monkeypatch):
    _team_lane(h, monkeypatch, lane(reason=None, next_period=30))
    h.lane_pickups = [SimpleNamespace(id=501, scoring_period_id=29)]
    h.cancel_prior = "in_progress"
    with pytest.raises(svc.StreamLaneBusy):
        run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="paused")))
    assert not h.steps


@pytest.mark.unit
def test_resume_needs_the_holder_and_picks_up_from_the_next_open_day(h, monkeypatch):
    monkeypatch.setattr(svc, "datetime", _clock(tip(MON) + timedelta(hours=2)))
    _team_lane(h, monkeypatch, lane(status="paused", next_period=28, next_decision_at=None))
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="active")))
    step = h.steps[0]
    assert step.fields["status"] == "active" and step.fields["next_period"] == 29 and step.event["action"] == "resumed"
    h.board = board([lineup_player(GUARD, "Guard", PG, "DEN", eligible=(PG, UT, BE))])
    with pytest.raises(svc.StreamLaneInvalid) as exc:
        run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="active")))
    assert exc.value.data["reason"] == "holder_gone"


@pytest.mark.unit
def test_resume_refuses_while_a_pickup_scheduled_during_the_pause_drops_the_holder(h, monkeypatch):
    """Paused, the lane's holder is the user's to drop; resuming over that pickup would have two plans for the spot."""
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    _team_lane(h, monkeypatch, lane(status="paused", next_period=28, next_decision_at=None))
    h.pending.append(svc.PendingPickup(1, 30, MON + timedelta(days=2), 99, HOLDER))
    with pytest.raises(svc.StreamLaneInvalid) as exc:
        run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="active")))
    assert exc.value.data["reason"] == "scheduled_out" and not h.steps
    # The lane's own pickup (one a pause could not cancel) is not in its way.
    h.pending[0] = svc.PendingPickup(1, 30, MON + timedelta(days=2), 99, HOLDER, lane_id=7)
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="active")))
    assert h.steps[0].fields["status"] == "active"


@pytest.mark.unit
def test_stop_cancels_the_lanes_pickup_unless_it_is_being_made(h, monkeypatch):
    _team_lane(h, monkeypatch, lane())
    h.lane_pickups = [SimpleNamespace(id=501, scoring_period_id=28)]
    run(svc.StreamLaneService.stop(TEAM, 7))
    assert h.cancelled[0] == 501 and h.steps[0].fields["status"] == "ended" and h.steps[0].fields["reason"] == "stopped"
    h.steps.clear()
    h.cancel_prior = "in_progress"
    with pytest.raises(svc.StreamLaneBusy):
        run(svc.StreamLaneService.stop(TEAM, 7))
    assert not h.steps
    _team_lane(h, monkeypatch, lane(status="ended"))
    with pytest.raises(svc.StreamLaneEnded):
        run(svc.StreamLaneService.stop(TEAM, 7))


# ---- Dime's lane chips (the Dime autopilot plan, step 4) -------------------------------------------


@pytest.fixture
def chip(monkeypatch):
    """Dime's lane chip, as `for_apply` hands it back once checked; `sent` is what was marked sent."""
    from services.dime import proposals, steering as ai_steering
    c = SimpleNamespace(row=SimpleNamespace(id=41, reason="Holder sits out the back-to-back"), asked=[], sent=[],
                        refuse=None)

    async def for_apply(proposal_id, user_id, team_id, kind, **match):
        c.asked.append((proposal_id, user_id, team_id, kind, match))
        if c.refuse:
            raise c.refuse
        return c.row

    async def mark_sent(proposal_id, **kw):
        c.sent.append(proposal_id)
    monkeypatch.setattr(ai_steering, "for_apply", for_apply)
    monkeypatch.setattr(proposals, "mark_sent", mark_sent)
    return c


@pytest.mark.unit
def test_dimes_start_is_checked_as_that_start_and_its_event_carries_dimes_reason(h, monkeypatch, chip):
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    run(svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER, proposal_id=41)))
    assert chip.asked == [(41, 11, 21, "lane", {"op": "start", "holder.espn_id": HOLDER})]
    _, event = h.inserted[0]
    assert (event["action"], event["reason"], event["detail"]) == ("started", "dime", chip.row.reason)
    assert chip.sent == [41]


@pytest.mark.unit
def test_dimes_pause_resume_and_stop_say_dime_did_it(h, monkeypatch, chip):
    _team_lane(h, monkeypatch, lane(reason=None))
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="paused", proposal_id=41)))
    step = h.steps[-1]
    assert (step.fields["reason"], step.fields["detail"]) == ("paused_by_dime", chip.row.reason)
    assert (step.event["reason"], step.event["detail"]) == ("paused_by_dime", chip.row.reason)
    assert chip.asked[-1][3:] == ("lane", {"op": "pause", "lane_id": 7}) and chip.sent == [41]

    monkeypatch.setattr(svc, "datetime", _clock(tip(MON) + timedelta(hours=2)))
    _team_lane(h, monkeypatch, lane(status="paused", next_period=28, next_decision_at=None))
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="active", proposal_id=41)))
    assert h.steps[-1].event["action"] == "resumed" and h.steps[-1].event["reason"] == "dime"
    assert chip.asked[-1][4] == {"op": "resume", "lane_id": 7}

    _team_lane(h, monkeypatch, lane())
    run(svc.StreamLaneService.stop(TEAM, 7, 41))
    step = h.steps[-1]
    assert step.fields["status"] == "ended" and step.fields["reason"] == "stopped_by_dime"
    assert step.event == {"action": "ended", "reason": "stopped_by_dime", "detail": chip.row.reason}
    assert chip.sent == [41, 41, 41]


@pytest.mark.unit
def test_a_chip_that_isnt_this_step_changes_nothing(h, monkeypatch, chip):
    from cv_core.errors import AppError, ConflictError
    _team_lane(h, monkeypatch, lane(reason=None))
    # A notify-only change is no chip's
    with pytest.raises(AppError, match="not what this chip proposes"):
        run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(notify="desk", proposal_id=41)))
    # A resume of a lane already running is stale
    with pytest.raises(ConflictError, match="already running"):
        run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="active", proposal_id=41)))
    chip.refuse = ConflictError("AI_PROPOSAL_NOT_PENDING", "Already sent")
    with pytest.raises(ConflictError, match="Already sent"):
        run(svc.StreamLaneService.stop(TEAM, 7, 41))
    assert not h.steps and not h.cancelled and chip.sent == []
    # A pause is never stale: a lane that reads paused may have a resume on its way, which only a pause behind it stops
    chip.refuse, sent = None, []
    _team_lane(h, monkeypatch, lane(status="paused"))

    async def update(team_id, req, row):
        sent.append((team_id, req.status, req.reason))
        return svc.lane_schema(row)
    monkeypatch.setattr(lane_flow, "update", update)
    run(svc.StreamLaneService.update(TEAM, LEAGUE, 7, StreamLaneUpdateReq(status="paused", proposal_id=41)))
    assert sent == [(21, "paused", "paused_by_dime")] and chip.sent == [41]


# ---- a settled lane pickup ------------------------------------------------------------------------


@pytest.mark.unit
def test_a_settled_pickup_tells_the_lane_and_its_email(h, monkeypatch):
    seen = []

    def noted(lane_id, pickup_id, status, reason, detail, add, drop, period, nba_date, now):
        seen.append((lane_id, pickup_id, status, add, drop))
        return {"lane_id": lane_id, "notify": "email", "projected": (FA2, "Projected"), "why": "replanned",
                "last_day": period == 33}
    monkeypatch.setattr(svc, "_note_pickup_settled", noted)
    row = SimpleNamespace(id=501, lane_id=7, add_player_id=FA, add_name="Free Agent", add_team="LAL",
                          drop_player_id=HOLDER, drop_name="Holder", scoring_period_id=29, nba_date=MON)
    note = run(svc.StreamLaneService.note_pickup_settled(row, "executed", None, None, NOON))
    assert seen == [(7, 501, "executed", (FA, "Free Agent", "LAL"), (HOLDER, "Holder"))]
    assert (note.lane_id, note.notify, note.why, note.projected.name) == (7, "email", "replanned", "Projected")
    assert note.last_day is False
    row.scoring_period_id = 33
    assert run(svc.StreamLaneService.note_pickup_settled(row, "executed", None, None, NOON)).last_day is True

    def broken(*args):
        raise RuntimeError("db down")
    monkeypatch.setattr(svc, "_note_pickup_settled", broken)
    assert run(svc.StreamLaneService.note_pickup_settled(row, "executed", None, None, NOON)) is None


def _clock(now):
    """`datetime` with a fixed now(), for the routes that read the clock."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)
    return Clock


# ---- the roster lock -------------------------------------------------------------------------------


@pytest.mark.unit
def test_a_protected_players_spot_cant_be_streamed(h, monkeypatch, protect):
    """A lane drops its spot's player at its first switch; Dime's lane chips come through here too."""
    monkeypatch.setattr(svc, "datetime", _clock(NOON))
    protect({21: [HOLDER]})
    for call in (svc.StreamLaneService.plan(TEAM, LEAGUE, StreamLanePlanReq(player_id=HOLDER)),
                 svc.StreamLaneService.start(TEAM, LEAGUE, StreamLaneStartReq(player_id=HOLDER))):
        with pytest.raises(svc.StreamLaneInvalid) as exc:
            run(call)
        assert exc.value.data["reason"] == "holder_protected"
        assert exc.value.message.startswith("Holder is protected, and a lane would drop him")
    assert not h.inserted


@pytest.mark.unit
def test_a_lane_whose_holder_is_protected_ends_at_its_next_decision(h, protect):
    """Protecting him stops the lane; this ends one whose pickup was being made at that moment."""
    protect({21: [HOLDER]})
    assert decide(h, lane(), tip(MON)) is None
    assert h.reads == 0
    (rec,) = h.recorded
    assert (rec.fields["status"], rec.fields["reason"]) == ("ended", "stopped_for_protected")


@pytest.mark.unit
def test_a_protected_holders_lane_waits_out_its_pending_pickup_first(h, protect):
    """Who holds the spot isn't known until that pickup settles (the check before ESPN refuses it)."""
    protect({21: [HOLDER]})
    h.lane_pending = True
    decide(h, lane(), tip(MON))
    assert not h.recorded and h.steps[0].fields["reason"] == "pickup_pending"


@pytest.mark.unit
def test_no_decision_is_made_while_the_protections_cant_be_read(h, monkeypatch):
    from services.moves import roster_protection

    async def down(team_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(roster_protection, "ids", down)
    decide(h, lane(), tip(MON))
    assert h.reads == 0 and not h.recorded and h.steps[0].fields["reason"] == "protections_unread"


@pytest.mark.unit
def test_a_stop_for_a_protection_says_why(h, monkeypatch):
    _team_lane(h, monkeypatch, lane())
    run(svc.StreamLaneService.stop(TEAM, 7, why=dict(reason="stopped_for_protected")))
    assert (h.steps[0].fields["status"], h.steps[0].fields["reason"]) == ("ended", "stopped_for_protected")


def _problem():
    from services.numbers.multi_stream_planner import Streamer
    from services.numbers.stream_planner import DayPlayer
    ut = 11
    return svc.LaneProblem([Streamer(1, (5.0, 0.0), frozenset({ut}))],
                           [Streamer(10, (20.0, 20.0), frozenset({ut}))],
                           [[DayPlayer(99, 30.0, frozenset({ut}))] for _ in range(2)], {ut: 2}, 1, (None, None), 2, {})


@pytest.mark.unit
def test_rusts_plan_is_waited_for_off_the_cpu_pool(monkeypatch):
    """A slow service must not hold a CPU slot: the call goes to a plain thread, never the CPU pool,
    and a plan the service can't answer is an error."""
    import threading

    from cv_core.errors import ServiceUnavailableError
    problem, rust = _problem(), object()
    asked, cpu = [], []
    loop_thread = threading.get_ident()     # asyncio.run drives the loop on this thread

    def answer_plan(*args, context, **kw):
        assert threading.get_ident() != loop_thread, "the service call ran on the event loop"
        asked.append((args, kw, context))
        return rust

    async def run_cpu(name, fn, *args, **kw):
        cpu.append(name)
        return fn(*args, **kw)

    monkeypatch.setattr(svc.optimizer_client, "answer_plan", answer_plan)
    monkeypatch.setattr(svc, "run_cpu", run_cpu)
    assert asyncio.run(svc.solve_lanes(problem, {"caller": "test"})) is rust
    assert cpu == [] and asked == [(
        (problem.holders, problem.candidates, problem.rest_by_day, problem.slots),
        {"adds": 1, "day_limits": (None, None), "rehold_after": 2, "position_room": {}, "sport": "nba",
         "starts_left": None}, {"caller": "test"})]

    monkeypatch.setattr(svc.optimizer_client, "answer_plan", unanswered)
    with pytest.raises(ServiceUnavailableError) as err:
        asyncio.run(svc.solve_lanes(problem, {"caller": "test"}))
    assert err.value.error_code == "PRICING_UNAVAILABLE" and cpu == []
