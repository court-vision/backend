"""
services.scheduled_pickup_service without ESPN, the writer or Postgres: boards come
from a dict keyed by the day asked for (None = today), the pool from a dict, both
writer calls from queues, and every repository function is an in-memory fake —
the roster-transaction harness, plus the day-D board and the lineup writer the seat
step needs.

Covers scheduling (gates, bounds, locks and waivers ignored, the window, duplicates),
the executor's branches (executed on D-1 as FUTURE_ROSTER and on D as ROSTER, the
seat step, every deferral and every settled outcome), and the run wrapper (claim,
writes-off release, a broken row).
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from core.errors import BadRequestError
from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.scheduled_pickup import LaneNotice, PickupExecuteReq, PickupLane, SchedulePickupReq
from services import fantasy_writer_client
from services import lineup_editor_service as editor
from services import roster_transaction_service as txn
from services import scheduled_pickup_service as svc
from services.espn_service import PoolEntry
from services.fantasy_writer_client import FantasyWriterAuthRejected, FantasyWriterRejected, FantasyWriterUnavailable, WriterResult
from services.lineup_read_service import LineupReadService
from services.stream_lane_service import DecidedLanes, StreamLaneService

PG, UT, BE, IR = 0, 11, 12, 13
COUNTS = {"0": 1, "11": 1, "12": 2, "13": 1}          # 4 non-IR seats
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=552315826, team_name="GloatingSoap369", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=1)
TEAM = SimpleNamespace(team_id=21, user_id=11, league_info_json="{}", league_id=None, league=None)
JOKIC, EDWARDS, KAWHI, EMBIID = 3112335, 4594268, 6450, 3059318
TODAY, DAY_D = date(2026, 10, 21), date(2026, 10, 22)       # ESPN days 2 and 3 (opening night = day 1)
NOW = datetime(2026, 10, 21, 23, 5, tzinfo=timezone.utc)    # 7:05 PM EDT Wed, after the first tip
DEADLINE = svc.et_at(DAY_D, time(19, 30))
ROLLOVER = svc.rollover_at(DAY_D)


def player(pid, name, slot=UT, *, team="DEN", game=False, started=False, locked=False, eligible=(PG, UT, BE)):
    return LineupPlayer(
        player_id=pid, name=name, team=team, lineup_slot_id=slot, lineup_slot=str(slot),
        eligible_slot_ids=list(eligible), eligible_slots=[str(s) for s in eligible], lineup_locked=locked,
        has_game_today=game, opponent="vs LAL" if game else None, game_time_et="19:30" if game else None,
        game_started=started, locked=locked or started, playable=game, avg_points=30.0, value_kind="fpts",
    )


def state(players, *, period=2, current=2, final=167, nba_date="2026-10-21", can_write=True, reason=None,
          version="v1", acq=None, first_tip="19:00"):
    return LineupState(
        provider=FantasyProvider.ESPN, team_name="GloatingSoap369", espn_team_id=1, nba_date=nba_date,
        scoring_period_id=period, scoring_period_source="provider", current_scoring_period_id=current,
        final_scoring_period_id=final, first_game_time_et=first_tip, slot_counts=COUNTS, slots=[],
        lock_type="INDIVIDUAL_GAME", players=players, can_write=can_write, write_blocked_reason=reason,
        roster_version=version, fetched_at="now", acquisitions=acq,
    )


def limits(**kw):
    """The league's add limits: four a matchup (10/20 - 10/26) unless told otherwise."""
    base = dict(per="matchup", limit=4, matchup_period_id=1, matchup_start=date(2026, 10, 20),
                matchup_end=date(2026, 10, 26), matchup_used=0)
    base.update(kw)
    return AcquisitionState(**base)


def with_limits(h, acq):
    """Today's board (and the boards the write re-reads) carry `acq`."""
    for boards in (h.boards, h.after_txn, h.after_lineup):
        for key, board in list(boards.items()):
            if key is None:
                boards[key] = board.model_copy(update={"acquisitions": acq})


def pool(pid=KAWHI, status="FREEAGENT", on_team=0, locked=False, name="Kawhi Leonard", team="LAC"):
    return PoolEntry(pid, status, on_team, locked, name, team, None)


def row(**kw):
    base = dict(id=1, team_id=21, user_id=11, add_player_id=KAWHI, drop_player_id=EDWARDS, add_name="Kawhi Leonard",
                add_team="LAC", drop_name="Anthony Edwards", drop_team="MIN", scoring_period_id=3, nba_date=DAY_D,
                not_before_at=NOW - timedelta(minutes=5), deadline_at=DEADLINE, next_attempt_at=NOW + svc.LEASE,
                attempts=1, status="pending", reason=None, detail=None, audit_id=None, lineup_audit_id=None,
                seated_slot_id=None, created_at=NOW - timedelta(days=1), updated_at=NOW, executed_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def h(monkeypatch):
    h = SimpleNamespace(boards={}, after_txn={}, after_lineup={}, reads=[], pool={}, pool_calls=[],
                        txn=[], txn_calls=[], lineup=[], lineup_calls=[], audits=[], updates=[],
                        settled=[], deferred=[], deferred_audit_ids=[], marked=[], team=(LEAGUE, dict(COUNTS)),
                        claimed=[], released=[], held=True, settle_crashes=False, lane_holders=set(),
                        lane_status="active", lane_runs=[], lane_notices=[], lanes_released=[],
                        lanes_requeued=0, lane_requeues=[], lanes_claimed=[], timed_by="events")

    async def fake_read(team_id, league_info, *, fallback_slot_counts=None, now=None, scoring_period_id=None,
                        with_values=True):
        h.reads.append(scoring_period_id)
        board = h.boards.get(scoring_period_id)
        if board is None:
            raise AssertionError(f"no board for scoring_period_id={scoring_period_id}")
        if isinstance(board, Exception):
            raise board
        return board

    async def fake_pool(league_info, player_ids, *, scoring_period_id=None):
        h.pool_calls.append((list(player_ids), scoring_period_id))
        return {pid: e for pid, e in h.pool.items() if pid in player_ids}

    async def fake_txn(payload):
        h.txn_calls.append(payload)
        nxt = h.txn.pop(0) if h.txn else WriterResult(True, 200, 200, "{}")
        if isinstance(nxt, Exception):
            raise nxt
        h.boards.update(h.after_txn)
        return nxt

    async def fake_lineup(payload):
        h.lineup_calls.append(payload)
        nxt = h.lineup.pop(0) if h.lineup else WriterResult(True, 200, 200, "{}")
        if isinstance(nxt, Exception):
            raise nxt
        h.boards.update(h.after_lineup)
        return nxt

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def audit_insert(user_id, team_id, nba_date, period, source, moves, key, kind="lineup"):
        h.audits.append({"team_id": team_id, "nba_date": nba_date, "period": period, "source": source,
                         "moves": moves, "key": key, "kind": kind})
        return len(h.audits)

    def audit_update(audit_id, status, *, provider_status=None, error=None):
        h.updates.append((audit_id, status, provider_status, error))

    # The fenced writes apply while `h.held` (the row is still this attempt's claim).
    def settle_row(pickup_id, attempts, now, **fields):
        if h.settle_crashes:
            raise RuntimeError("the worker died")
        h.settled.append((pickup_id, fields))
        return h.held

    def defer_row(pickup_id, attempts, now, when, reason, detail, audit_id):
        h.deferred.append((pickup_id, when, reason, detail))
        h.deferred_audit_ids.append(audit_id)
        return h.held

    def mark_in_flight(pickup_id, attempts, audit_id, now, lease_until):
        h.marked.append((pickup_id, attempts, audit_id, lease_until, len(h.txn_calls)))
        return h.held

    monkeypatch.setattr(LineupReadService, "read", staticmethod(fake_read))
    monkeypatch.setattr(txn.EspnService, "get_player_pool_entries", staticmethod(fake_pool))
    monkeypatch.setattr(fantasy_writer_client, "apply_transaction", fake_txn)
    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", fake_lineup)
    for module in (svc, txn, editor):
        monkeypatch.setattr(module, "run_db", direct_run_db)
    for module in (txn, editor):
        monkeypatch.setattr(module, "_audit_insert", audit_insert)
        monkeypatch.setattr(module, "_audit_update", audit_update)
    monkeypatch.setattr(svc, "_load_team_for_job", lambda team_id, user_id: h.team)
    monkeypatch.setattr(svc, "_settle_row", settle_row)
    monkeypatch.setattr(svc, "_defer_row", defer_row)
    monkeypatch.setattr(svc, "_mark_in_flight", mark_in_flight)
    monkeypatch.setattr(svc, "_lane_holders", lambda team_id: h.lane_holders)   # no lane unless a test sets one
    monkeypatch.setattr(svc, "_lane_status", lambda lane_id: h.lane_status)
    monkeypatch.setattr(svc, "_timed_by", lambda team_id, pickup_id: h.timed_by)   # due events unless a test says

    async def no_lanes_due(now, limit, ids=None):
        h.lane_runs.append((now, limit) if ids is None else (now, limit, ids))
        return DecidedLanes(notices=list(h.lane_notices), requeued=h.lanes_requeued, claimed=tuple(h.lanes_claimed))

    async def release_lanes(now, until, ids=None):
        h.lanes_released.append((now, until) if ids is None else (now, until, ids))
        return 0

    async def requeue_lanes(now, ids, claimed=(), *, due=True):
        h.lane_requeues.append((list(ids), due))
        return 0

    monkeypatch.setattr(StreamLaneService, "decide_due", staticmethod(no_lanes_due))
    monkeypatch.setattr(StreamLaneService, "release_due", staticmethod(release_lanes))
    monkeypatch.setattr(StreamLaneService, "requeue", staticmethod(requeue_lanes))
    monkeypatch.setattr(svc, "_lease_from_now", lambda now: now + svc.LEASE)   # the wall clock stays out of it
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    return h


def arrange_day_before(h, *, drop_game=False, drop_started=False):
    """Wednesday evening (ESPN day 2), pickup for Thursday (day 3): Jokic plays tonight,
    Edwards (the drop) sits at BE today and at PG on Thursday's board. A swap after
    tonight's first tip is next-day business: today's board stays as it was, and only
    Thursday's shows it."""
    jokic = player(JOKIC, "Nikola Jokic", UT, game=True, started=True)
    edwards = player(EDWARDS, "Anthony Edwards", BE, team="MIN", game=drop_game, started=drop_started)
    h.boards = {None: state([jokic, edwards]),
                3: state([player(JOKIC, "Nikola Jokic", UT), player(EDWARDS, "Anthony Edwards", PG, team="MIN")],
                         period=3, nba_date="2026-10-22", version="d3")}
    h.pool = {KAWHI: pool()}
    kawhi = player(KAWHI, "Kawhi Leonard", BE, team="LAC")
    h.after_txn = {None: h.boards[None],
                   3: state([player(JOKIC, "Nikola Jokic", UT), kawhi], period=3, nba_date="2026-10-22", version="d3b")}
    h.after_lineup = {3: state([player(JOKIC, "Nikola Jokic", UT), player(KAWHI, "Kawhi Leonard", PG, team="LAC")],
                               period=3, nba_date="2026-10-22", version="d3c")}


def arrange_day_of(h):
    """Thursday morning (ESPN day 3 = the pickup's day): the drop sits at PG with no game yet."""
    jokic = player(JOKIC, "Nikola Jokic", UT, game=True)
    edwards = player(EDWARDS, "Anthony Edwards", PG, team="MIN")
    h.boards = {None: state([jokic, edwards], period=3, current=3, nba_date="2026-10-22")}
    h.pool = {KAWHI: pool()}
    kawhi = player(KAWHI, "Kawhi Leonard", BE, team="LAC")
    h.after_txn = {None: state([jokic, kawhi], period=3, current=3, nba_date="2026-10-22", version="v2")}
    h.after_lineup = {None: state([jokic, player(KAWHI, "Kawhi Leonard", PG, team="LAC")], period=3, current=3,
                                  nba_date="2026-10-22", version="v3")}


def execute(h, r=None, now=NOW):
    return run(svc.ScheduledPickupService._execute_one(r or row(), now))


def unreachable(cause):
    """The writer client's outage raised `from` a cause that never left this process."""
    exc = FantasyWriterUnavailable("down", espn_status=None)
    exc.__cause__ = cause
    return exc


# ---- executed ------------------------------------------------------------------------


@pytest.mark.unit
def test_executed_the_day_before_sends_todays_transaction_and_a_future_roster_seat(h):
    arrange_day_before(h)
    r = execute(h)

    assert (r.outcome, r.reason, r.verified, r.seated_slot, r.audit_id) == ("executed", None, True, "PG", 1)
    assert r.team_name == "GloatingSoap369" and r.add.name == "Kawhi Leonard" and r.drop.name == "Anthony Edwards"
    pickup_id, fields = h.settled[0]
    assert pickup_id == 1 and fields["status"] == "executed" and fields["executed_at"] == NOW
    assert (fields["audit_id"], fields["lineup_audit_id"], fields["seated_slot_id"]) == (1, 2, PG)
    # the add/drop goes out against today's board, as a same-day transaction
    t = h.txn_calls[0]
    assert (t["add_player_id"], t["drop_player_id"], t["scoring_period_id"]) == (KAWHI, EDWARDS, 2)
    assert "current_scoring_period_id" not in t
    # the seat goes out against Thursday's board, as FUTURE_ROSTER, into the drop's old seat
    s = h.lineup_calls[0]
    assert (s["scoring_period_id"], s["current_scoring_period_id"]) == (3, 2)
    assert s["moves"] == [{"player_id": KAWHI, "from_slot_id": BE, "to_slot_id": PG}]
    assert [(a["source"], a["kind"]) for a in h.audits] == [("scheduled", "transaction"), ("scheduled", "lineup")]
    assert h.updates == [(1, "applied", 200, None), (2, "applied", 200, None)]
    assert h.pool_calls == [([KAWHI], 2)]
    assert h.reads == [None, 3, 3, 3, 3]        # today, D for the seat, D verify, D after the add, D verify


@pytest.mark.unit
def test_executed_on_the_day_itself_seats_him_with_a_plain_roster_write(h):
    arrange_day_of(h)
    r = execute(h)

    assert (r.outcome, r.seated_slot, r.verified) == ("executed", "PG", True)
    assert h.txn_calls[0]["scoring_period_id"] == 3
    s = h.lineup_calls[0]
    assert s["scoring_period_id"] == 3 and "current_scoring_period_id" not in s
    assert h.reads == [None, None, None, None]


@pytest.mark.unit
def test_no_open_seat_leaves_him_on_the_bench_and_the_pickup_executed(h):
    arrange_day_before(h)
    full = state([player(JOKIC, "Nikola Jokic", UT), player(EMBIID, "Joel Embiid", PG, team="PHI"),
                  player(KAWHI, "Kawhi Leonard", BE, team="LAC")], period=3, nba_date="2026-10-22", version="d3b")
    h.after_txn[3] = full
    r = execute(h)

    assert (r.outcome, r.seated_slot, r.detail) == ("executed", None, "seat:no_open_slot")
    assert h.lineup_calls == [] and h.settled[0][1]["seated_slot_id"] is None


@pytest.mark.unit
def test_a_refused_seat_never_undoes_the_pickup(h):
    arrange_day_before(h)
    h.lineup = [FantasyWriterRejected("Lineup locked.", espn_status=400, espn_error_code="X")]
    r = execute(h)
    assert r.outcome == "executed" and r.seated_slot is None
    assert r.detail.startswith("seat:ROSTER_WRITE_REJECTED: Lineup locked.")
    assert h.settled[0][1]["status"] == "executed"


@pytest.mark.unit
def test_an_unverified_add_is_still_executed(h):
    arrange_day_before(h)
    h.after_txn = {None: h.boards[None], 3: h.boards[3]}       # the re-read does not show him yet
    r = execute(h)
    assert (r.outcome, r.reason, r.verified) == ("executed", "unverified", False)
    assert r.detail == "seat:not_on_board"


@pytest.mark.unit
def test_a_missing_drop_with_a_seat_free_becomes_add_only(h):
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT, game=True)])   # Edwards gone, 1 of 4 seats used
    r = execute(h)
    assert (r.outcome, r.reason) == ("executed", "drop_missing")
    assert h.txn_calls[0]["drop_player_id"] is None and h.txn_calls[0]["add_player_id"] == KAWHI


@pytest.mark.unit
def test_a_missing_drop_without_a_seat_is_skipped(h):
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT), player(EMBIID, "Joel Embiid", PG),
                            player(3, "Three", BE), player(4, "Four", BE)])             # 4 of 4 seats
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "drop_missing") and h.txn_calls == []


@pytest.mark.unit
def test_already_rostered_after_an_earlier_landed_write_is_executed_and_seated(h):
    arrange_day_before(h)
    h.boards[None] = h.after_txn[None]
    h.boards[3] = h.after_txn[3]
    r = execute(h, row(audit_id=41))
    assert (r.outcome, r.reason, r.audit_id, r.seated_slot) == ("executed", "already_rostered", 41, "PG")
    assert h.txn_calls == [] and len(h.lineup_calls) == 1


@pytest.mark.unit
def test_already_on_roster_by_hand_is_skipped(h):
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT, game=True, started=True),
                            player(KAWHI, "Kawhi Leonard", BE, team="LAC")])
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "already_on_roster") and h.txn_calls == []


# ---- deferred -------------------------------------------------------------------------


@pytest.mark.unit
def test_a_drop_who_plays_tonight_is_still_swapped_at_the_tip(h):
    # After D-1's first tip the swap is next-day business on ESPN: he plays out tonight on the roster.
    arrange_day_before(h, drop_game=True)
    r = execute(h)
    assert (r.outcome, r.seated_slot) == ("executed", "PG")
    assert h.txn_calls[0]["drop_player_id"] == EDWARDS and h.deferred == []


@pytest.mark.unit
def test_a_locked_drop_the_day_before_is_still_sent(h):
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT, game=True),
                            player(EDWARDS, "Anthony Edwards", BE, team="MIN", locked=True)])
    r = execute(h)
    assert r.outcome == "executed" and h.txn_calls[0]["drop_player_id"] == EDWARDS


@pytest.mark.unit
def test_a_locked_add_the_day_before_is_still_sent(h):
    arrange_day_before(h)
    h.pool = {KAWHI: pool(locked=True)}
    r = execute(h)
    assert r.outcome == "executed" and h.txn_calls[0]["add_player_id"] == KAWHI


@pytest.mark.unit
def test_at_the_rollover_with_espn_still_on_the_day_before_the_swap_still_goes(h):
    # 3:00 AM Thursday ET, the board still says day 2 and the drop's game ran last night.
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT), player(EDWARDS, "Anthony Edwards", BE, team="MIN",
                                                                       game=True, started=True)])
    r = execute(h, now=ROLLOVER)
    assert r.outcome == "executed" and len(h.txn_calls) == 1


@pytest.mark.unit
def test_the_day_before_waits_for_tonights_first_tip_on_the_fresh_board(h):
    # Scheduled while the schedule showed no games tonight (a 3:00 AM window); they have landed since.
    # Sent now it would be same-day business on ESPN, and Edwards would lose his game tonight.
    arrange_day_before(h, drop_game=True)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT, game=True),
                            player(EDWARDS, "Anthony Edwards", BE, team="MIN", game=True)], first_tip="19:30")
    early = svc.rollover_at(TODAY) + timedelta(minutes=1)
    r = execute(h, row(not_before_at=svc.rollover_at(TODAY)), now=early)
    tip = svc.et_at(TODAY, time(19, 30)) + svc.TIP_MARGIN
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "before_first_tip", tip)
    assert h.txn_calls == [] and h.marked == [] and h.settled == []


@pytest.mark.unit
def test_the_day_before_waits_out_the_margin_after_the_first_tip(h):
    arrange_day_before(h, drop_game=True)
    at_tip = svc.et_at(TODAY, time(19, 0))
    r = execute(h, now=at_tip)
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "before_first_tip", at_tip + svc.RETRY)
    assert h.txn_calls == []


@pytest.mark.unit
def test_a_day_before_without_games_sends_at_its_rollover(h):
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT), player(EDWARDS, "Anthony Edwards", BE, team="MIN")],
                           first_tip=None)
    r = execute(h, row(not_before_at=svc.rollover_at(TODAY)), now=svc.rollover_at(TODAY) + timedelta(minutes=1))
    assert r.outcome == "executed" and h.txn_calls[0]["drop_player_id"] == EDWARDS


@pytest.mark.unit
def test_a_locked_add_on_the_day_has_expired(h):
    arrange_day_of(h)
    h.pool = {KAWHI: pool(locked=True)}
    r = execute(h)
    assert (r.outcome, r.reason) == ("expired", "locked_on_day")


@pytest.mark.unit
def test_waivers_retry_hourly(h):
    arrange_day_before(h)
    h.pool = {KAWHI: pool(status="WAIVERS")}
    r = execute(h)
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "add_on_waivers", NOW + svc.WAIVER_RETRY)


@pytest.mark.unit
def test_writer_outage_retries_in_five_minutes_and_audits_the_failure(h):
    arrange_day_before(h)
    h.txn = [unreachable(httpx.ConnectError("connection refused"))]
    r = execute(h)
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "writer_unavailable", NOW + svc.WRITER_RETRY)
    assert h.updates == [(1, "failed", None, "down")] and h.lineup_calls == []


@pytest.mark.unit
def test_a_provider_read_error_retries(h):
    arrange_day_before(h)
    h.boards[None] = RuntimeError("espn 503")
    r = execute(h)
    assert (r.outcome, r.reason, r.detail) == ("deferred", "provider_error", "espn 503")


@pytest.mark.unit
def test_a_deferral_past_the_deadline_expires_the_row(h):
    arrange_day_before(h)
    h.pool = {KAWHI: pool(status="WAIVERS")}
    r = execute(h, row(deadline_at=NOW + timedelta(minutes=30)))
    assert (r.outcome, r.reason) == ("expired", "deadline") and r.detail.startswith("add_on_waivers")
    assert h.deferred == [] and h.settled[0][1]["status"] == "expired"


@pytest.mark.unit
def test_the_attempt_budget_fails_the_row(h):
    arrange_day_before(h)
    h.pool = {KAWHI: pool(status="WAIVERS")}
    r = execute(h, row(attempts=svc.MAX_ATTEMPTS))
    assert (r.outcome, r.reason) == ("failed", "max_attempts")


@pytest.mark.unit
def test_a_write_out_on_the_last_attempt_still_gets_one_attempt_to_confirm_it(h):
    arrange_day_before(h)
    h.txn = [FantasyWriterUnavailable("timed out", espn_status=None)]
    r = execute(h, row(attempts=svc.MAX_ATTEMPTS))
    assert (r.outcome, r.reason) == ("deferred", "writer_unavailable") and h.settled == []

    h.boards[None] = RuntimeError("espn 503")    # ... and only one: a confirming read that fails ends it
    r = execute(h, row(attempts=svc.MAX_ATTEMPTS + 1, audit_id=1), now=NOW + svc.WRITER_RETRY)
    assert (r.outcome, r.reason) == ("failed", "max_attempts") and len(h.txn_calls) == 1


# ---- settled without a write ------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("entry", [pool(status="ONTEAM", on_team=4), None])
def test_a_player_who_is_gone_is_the_no_op(h, entry):
    arrange_day_before(h)
    h.pool = {KAWHI: entry} if entry else {}
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "unavailable") and h.txn_calls == []
    assert h.settled[0][1]["status"] == "skipped"


@pytest.mark.unit
def test_a_passed_day_has_expired(h):
    arrange_day_of(h)
    h.boards[None] = state([], period=4, current=4, nba_date="2026-10-23")
    r = execute(h)
    assert (r.outcome, r.reason) == ("expired", "day_passed")


@pytest.mark.unit
def test_the_deadline_is_checked_before_anything_is_sent(h):
    arrange_day_of(h)
    r = execute(h, now=DEADLINE)
    assert (r.outcome, r.reason) == ("expired", "deadline") and h.txn_calls == []


@pytest.mark.unit
def test_roster_full_is_skipped_and_a_position_limit_fails(h):
    arrange_day_before(h)
    h.txn = [FantasyWriterRejected("Roster is full.", espn_status=400, espn_error_code="TRAN_ROSTER_FULL")]
    r = execute(h)
    assert (r.outcome, r.reason, r.detail) == ("skipped", "roster_full", "Roster is full.")

    h.settled.clear(); h.txn_calls.clear()
    arrange_day_before(h)
    h.txn = [FantasyWriterRejected("Too many players with default position C (maximum 4)", espn_status=400,
                                   espn_error_code="TRAN_ROSTER_POSITION_LIMIT_EXCEEDED")]
    r = execute(h)
    assert (r.outcome, r.reason) == ("failed", "espn_rejected")
    assert r.detail == "Too many players with default position C (maximum 4)"


@pytest.mark.unit
def test_an_unknown_rejection_the_day_before_gets_one_more_try_at_the_rollover(h):
    arrange_day_before(h)
    h.txn = [FantasyWriterRejected("Player is locked.", espn_status=400, espn_error_code="TRAN_SOMETHING_LOCKED")]
    rw = row()
    r = execute(h, rw)
    assert (r.outcome, r.reason, r.next_attempt_at, r.detail) == ("deferred", "espn_rejected", ROLLOVER, "Player is locked.")
    assert rw.audit_id is None            # nothing landed: the retry may send
    assert h.settled == []


@pytest.mark.unit
def test_an_unknown_rejection_on_the_day_itself_fails(h):
    arrange_day_of(h)
    h.txn = [FantasyWriterRejected("Player is locked.", espn_status=400, espn_error_code="TRAN_SOMETHING_LOCKED")]
    r = execute(h)
    assert (r.outcome, r.reason) == ("failed", "espn_rejected")


# ---- acquisition limits ------------------------------------------------------------------


@pytest.mark.unit
def test_a_used_up_matchup_skips_the_pickup_without_sending(h):
    arrange_day_before(h)
    with_limits(h, limits(matchup_used=4))
    r = execute(h)
    assert (r.outcome, r.reason, r.detail) == ("skipped", "acquisition_limit", "Every add this matchup allows is used (4 of 4)")
    assert h.txn_calls == [] and h.marked == []


@pytest.mark.unit
def test_room_left_in_the_matchup_sends(h):
    arrange_day_before(h)
    with_limits(h, limits(matchup_used=3))
    assert execute(h).outcome == "executed"


# ---- a pickup Dime scheduled itself ---------------------------------------------------


@pytest.fixture
def dime(h, monkeypatch):
    """Dime acts on adds and drops on team 21, and may: every switch on, the team unpaused, daily actions at AI.
    `committed_under` is the automation the pickup's chip was committed under (None: no action on record)."""
    from services.ai import acting
    d = SimpleNamespace(pilot=SimpleNamespace(team_id=21, user_id=11, ai_rows=["daily_actions"], autopilot=False,
                                              restore=None, paused_at=None, paused_by=None, paused_reason=None),
                        committed_under=None, asked=[])

    async def autopilot_row(team_id):
        return d.pilot

    async def committed_under(pickup_id):
        d.asked.append(pickup_id)
        return d.committed_under

    monkeypatch.setattr(acting, "_autopilot_row", autopilot_row)
    monkeypatch.setattr(acting, "_pickup_committed_under", committed_under)
    for name, value in (("ai_enabled", True), ("autopilot_enabled", True),
                        ("ai_agent_user_ids", [11])):
        monkeypatch.setattr(svc.settings, name, value)
    return d


@pytest.mark.unit
def test_a_pickup_dime_scheduled_goes_while_dime_still_acts_and_is_audited_as_its(h, dime):
    arrange_day_before(h)
    assert execute(h, row(made_by_autopilot=True)).outcome == "executed"
    assert h.audits[0]["source"] == "autopilot"


@pytest.mark.unit
def test_under_the_autopilot_switch_a_pickup_dime_scheduled_goes_too(h, dime):
    arrange_day_before(h)
    dime.pilot.ai_rows, dime.pilot.autopilot = [], True
    assert execute(h, row(made_by_autopilot=True)).outcome == "executed"


@pytest.mark.unit
@pytest.mark.parametrize("change, reason", [
    (lambda d, s: setattr(d.pilot, "paused_at", NOW - timedelta(hours=1)), "dime_paused"),
    (lambda d, s: setattr(d.pilot, "ai_rows", ["lineup"]), "dime_not_acting"),
    (lambda d, s: setattr(d.pilot, "ai_rows", []), "dime_not_acting"),
    (lambda d, s: setattr(s, "autopilot_enabled", False), "dime_off"),
    (lambda d, s: setattr(s, "ai_enabled", False), "dime_off"),
    (lambda d, s: setattr(s, "ai_agent_user_ids", []), "dime_not_allowed"),
])
def test_a_pickup_dime_scheduled_is_skipped_unsent_once_dime_no_longer_acts_there(h, dime, monkeypatch, change, reason):
    arrange_day_before(h)
    change(dime, svc.settings)       # since it was scheduled: the owner paused Dime, moved daily actions below AI, or a switch went off
    r = execute(h, row(made_by_autopilot=True))
    assert (r.outcome, r.reason) == ("skipped", reason) and r.detail
    assert h.txn_calls == [] and h.marked == [] and h.reads == []    # nothing read from ESPN, nothing sent


@pytest.mark.unit
def test_a_pickup_an_event_check_in_scheduled_goes_while_late_scratches_are_at_ai(h, dime):
    arrange_day_before(h)
    dime.pilot.ai_rows, dime.committed_under = ["late_scratch"], "late_scratch"     # daily actions were never at AI here
    assert execute(h, row(made_by_autopilot=True)).outcome == "executed"
    assert dime.asked == [1] and h.audits[0]["source"] == "autopilot"


@pytest.mark.unit
def test_a_pickup_an_event_check_in_scheduled_is_skipped_once_late_scratches_leave_ai(h, dime):
    arrange_day_before(h)
    dime.committed_under = "late_scratch"          # daily actions at AI don't carry a late scratch's pickup
    r = execute(h, row(made_by_autopilot=True))
    assert (r.outcome, r.reason) == ("skipped", "dime_not_acting")
    assert r.detail == "Late scratches and news aren't at AI on this team any more"
    assert h.txn_calls == [] and h.marked == [] and h.reads == []


@pytest.mark.unit
def test_a_pickup_with_no_action_on_record_is_asked_about_daily_actions(h, dime):
    arrange_day_before(h)
    dime.pilot.ai_rows = ["late_scratch"]
    r = execute(h, row(made_by_autopilot=True))
    assert (r.outcome, r.reason, r.detail) == ("skipped", "dime_not_acting",
                                               "Daily actions aren't at AI on this team any more")


@pytest.mark.unit
def test_a_pickup_dime_scheduled_may_take_the_matchup_s_last_add(h, dime):
    """No add is kept back for the user (James, 2026-11-15)."""
    arrange_day_before(h)
    with_limits(h, limits(matchup_used=3))         # the user used adds since: 1 left
    assert execute(h, row(made_by_autopilot=True)).outcome == "executed"


@pytest.mark.unit
def test_a_pickup_the_user_scheduled_is_never_asked_about_dime(h, monkeypatch):
    from services.ai import acting

    async def never(*args):
        raise AssertionError("asked about Dime")

    monkeypatch.setattr(acting, "pickup_block", never)
    arrange_day_before(h)
    with_limits(h, limits(matchup_used=3))         # the last add is the user's to use
    assert execute(h, row(made_by_autopilot=False)).outcome == "executed"


@pytest.mark.unit
def test_a_write_dime_already_sent_is_confirmed_from_the_board_even_after_a_pause(h, dime):
    arrange_day_before(h)
    dime.pilot.paused_at = NOW
    r = execute(h, row(made_by_autopilot=True, audit_id=41))
    assert (r.outcome, r.reason) == ("failed", "interrupted")      # read, never sent again, as for any pickup
    assert h.txn_calls == []


@pytest.mark.unit
def test_a_per_game_day_limit_lets_several_adds_go_on_one_day_until_the_matchup_s_are_used(h):
    """One add for each day with games is a matchup total (James's league, 2026-11-15): three adds
    made on one day leave this one room, and it is skipped only once the week's seven are used."""
    arrange_day_before(h)
    with_limits(h, limits(per="game_day", per_game_day=1, game_days=7, limit=7, matchup_used=3))
    assert execute(h).outcome == "executed"

    h.settled.clear()
    arrange_day_before(h)
    with_limits(h, limits(per="game_day", per_game_day=1, game_days=7, limit=7, matchup_used=7))
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "acquisition_limit")


@pytest.mark.unit
def test_espn_refusing_a_per_game_day_limit_inside_the_matchup_is_skipped(h):
    """Its adds are the matchup's: the rollover into the pickup's day brings none back."""
    arrange_day_before(h)
    with_limits(h, limits(per="game_day", per_game_day=1, game_days=7, limit=7, matchup_used=6))
    h.txn = [FantasyWriterRejected("You have reached the acquisition limit for this matchup.", espn_status=400,
                                   espn_error_code="TRAN_SOMETHING_NEW")]
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "acquisition_limit")


@pytest.mark.unit
def test_espn_refusing_a_used_up_matchup_skips(h):
    arrange_day_before(h)
    with_limits(h, limits(matchup_used=3))        # the counter lags: ESPN knows better
    h.txn = [FantasyWriterRejected("Matchup acquisition limit reached", espn_status=400, espn_error_code=None)]
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "acquisition_limit")


@pytest.mark.unit
def test_dead_cookies_fail_the_row(h):
    arrange_day_before(h)
    h.txn = [FantasyWriterAuthRejected("nope", espn_status=401)]
    r = execute(h)
    assert (r.outcome, r.reason) == ("failed", "auth_expired")


@pytest.mark.unit
def test_a_blocked_board_fails_for_a_lasting_reason_and_waits_for_a_passing_one(h):
    arrange_day_before(h)
    h.boards[None] = state([], can_write=False, reason="no_credentials")
    assert (execute(h).outcome, execute(h).reason) == ("failed", "can_write:no_credentials")
    h.boards[None] = state([], can_write=False, reason="no_scoring_period")
    assert execute(h).outcome == "deferred"


@pytest.mark.unit
def test_a_missing_team_fails_the_row(h, monkeypatch):
    from core.errors import NotFoundError

    def gone(team_id, user_id):
        raise NotFoundError("TEAM_NOT_FOUND", "Team not found")
    monkeypatch.setattr(svc, "_load_team_for_job", gone)
    r = execute(h)
    assert (r.outcome, r.reason) == ("failed", "team_not_found")


# ---- a write goes out once ---------------------------------------------------------------


@pytest.mark.unit
def test_the_write_is_marked_in_flight_on_the_row_before_it_is_sent(h):
    arrange_day_before(h)
    r = execute(h)
    assert (r.outcome, r.audit_id) == ("executed", 1)
    # pickup 1, still held by claim 1, takes audit row 1 and a lease from the send — before anything went out
    assert h.marked == [(1, 1, 1, NOW + svc.LEASE, 0)]
    assert len(h.txn_calls) == 1 and h.settled[0][1]["audit_id"] == 1


@pytest.mark.unit
def test_a_row_cancelled_or_claimed_again_before_the_send_is_left_alone(h):
    arrange_day_before(h)
    h.held = False
    assert execute(h) is None
    assert h.txn_calls == [] and h.settled == [] and h.deferred == []
    assert h.updates == [(1, "failed", None, "not_sent: the pickup was cancelled or claimed by another run "
                                             "before its write was sent")]


@pytest.mark.unit
def test_a_write_that_landed_before_the_worker_died_is_executed_by_the_next_attempt(h):
    arrange_day_before(h)
    h.settle_crashes = True                      # ESPN took the add, then the worker died before settling
    with pytest.raises(RuntimeError):
        execute(h)
    assert len(h.txn_calls) == 1 and h.marked[0][2] == 1

    h.settle_crashes = False                     # the lease runs out and the next run claims the row
    r = execute(h, row(attempts=2, audit_id=1))
    assert (r.outcome, r.reason, r.audit_id, r.verified, r.seated_slot) == ("executed", "already_rostered", 1, True, "PG")
    assert len(h.txn_calls) == 1                 # never sent a second time


@pytest.mark.unit
def test_a_write_the_board_does_not_show_fails_and_is_never_sent_again(h):
    arrange_day_before(h)                        # no Kawhi on today's or D's board: the write never landed
    r = execute(h, row(audit_id=41))
    assert (r.outcome, r.reason, r.audit_id) == ("failed", "interrupted", 41)
    assert h.txn_calls == [] and h.pool_calls == [] and h.lineup_calls == []
    assert h.reads == [None, 3]


@pytest.mark.unit
def test_a_timed_out_write_the_day_before_that_shows_only_on_ds_board_is_executed_and_seated(h):
    arrange_day_before(h, drop_game=True)
    h.txn = [FantasyWriterUnavailable("timed out", espn_status=None)]
    assert execute(h).outcome == "deferred" and h.deferred_audit_ids == [1]

    h.boards[3] = h.after_txn[3]                 # ESPN took it as next-day business; today's roster is unchanged
    r = execute(h, row(attempts=2, audit_id=1), now=NOW + svc.WRITER_RETRY)
    assert (r.outcome, r.reason, r.audit_id, r.verified, r.seated_slot) == ("executed", "already_rostered", 1, True, "PG")
    assert len(h.txn_calls) == 1 and h.lineup_calls[0]["scoring_period_id"] == 3


@pytest.mark.unit
def test_an_unreadable_ds_board_keeps_the_write_in_flight_instead_of_failing_it(h):
    arrange_day_before(h)
    h.boards[3] = RuntimeError("espn 503")
    r = execute(h, row(audit_id=41))
    assert (r.outcome, r.reason, r.detail) == ("deferred", "provider_error", "espn 503")
    assert h.deferred_audit_ids == [41] and h.settled == [] and h.txn_calls == []


@pytest.mark.unit
def test_a_writer_timeout_keeps_the_write_in_flight_and_the_retry_only_reads(h):
    arrange_day_before(h)
    h.txn = [FantasyWriterUnavailable("timed out", espn_status=None)]   # no answer: it may have reached ESPN
    r = execute(h)
    assert (r.outcome, r.reason, r.next_attempt_at) == ("deferred", "writer_unavailable", NOW + svc.WRITER_RETRY)
    assert h.deferred_audit_ids == [1]

    r = execute(h, row(attempts=2, audit_id=1), now=NOW + svc.WRITER_RETRY)
    assert (r.outcome, r.reason) == ("failed", "interrupted") and len(h.txn_calls) == 1


@pytest.mark.unit
@pytest.mark.parametrize("cause", [httpx.ConnectError("connection refused"), httpx.ConnectTimeout("connect"),
                                   TimeoutError()])
def test_a_writer_that_was_never_reached_is_retried_with_a_fresh_send(h, cause):
    arrange_day_before(h)
    h.txn = [unreachable(cause)]
    assert execute(h).outcome == "deferred" and h.deferred_audit_ids == [None]   # the mark is cleared

    r = execute(h, row(attempts=2), now=NOW + svc.WRITER_RETRY)
    assert r.outcome == "executed" and len(h.txn_calls) == 2


@pytest.mark.unit
def test_a_write_out_near_the_deadline_waits_for_the_board_instead_of_expiring(h):
    arrange_day_before(h)
    h.txn = [FantasyWriterUnavailable("timed out", espn_status=None)]
    near = NOW + timedelta(minutes=2)
    r = execute(h, row(deadline_at=near))
    assert (r.outcome, r.reason) == ("deferred", "writer_unavailable") and h.settled == []

    h.boards = dict(h.after_txn)                 # it had landed after all; the retry comes after the deadline
    r = execute(h, row(attempts=2, audit_id=1, deadline_at=near), now=NOW + svc.WRITER_RETRY)
    assert (r.outcome, r.reason) == ("executed", "already_rostered") and len(h.txn_calls) == 1


@pytest.mark.unit
@pytest.mark.parametrize("board", [
    state([player(KAWHI, "Kawhi Leonard", BE, team="LAC")], period=4, current=4, nba_date="2026-10-23"),  # D passed
    state([player(KAWHI, "Kawhi Leonard", BE, team="LAC")], can_write=False, reason="not_team_owner"),    # read-only
])
def test_a_confirmed_write_is_not_seated_after_its_day_or_on_a_read_only_board(h, board):
    arrange_day_of(h)
    h.boards[None] = board
    h.boards[3] = state([player(KAWHI, "Kawhi Leonard", BE, team="LAC")], period=3, nba_date="2026-10-22")
    r = execute(h, row(audit_id=41))
    assert (r.outcome, r.seated_slot) == ("executed", None) and h.lineup_calls == []
    # the day before, the confirm reads D's board too; nothing reads it to seat him
    assert h.reads == ([None, 3] if board.scoring_period_id < 3 else [None])


# ---- execute_due ------------------------------------------------------------------------


@pytest.mark.unit
def test_execute_due_claims_then_attempts_each_row(h, monkeypatch):
    arrange_day_before(h)
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): h.claimed.append((now, limit)) or [row(), row(id=2, add_player_id=EMBIID)])
    h.pool = {KAWHI: pool(), EMBIID: pool(pid=EMBIID, status="ONTEAM", on_team=4, name="Joel Embiid", team="PHI")}
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(limit=4, now=NOW)))
    assert h.claimed == [(NOW, 4)]
    assert resp.data.due == 2 and [r.outcome for r in resp.data.results] == ["executed", "skipped"]


@pytest.mark.unit
def test_execute_due_with_writes_off_pushes_rows_back_without_claiming(h, monkeypatch):
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): pytest.fail("must not claim"))
    monkeypatch.setattr(svc, "_release_due",
                        lambda now, until, ids=None, lane_ids=(): h.released.append((now, until, ids)) or 3)
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(now=NOW)))
    assert h.released == [(NOW, NOW + svc.RETRY, None)]                   # a hand call: every due row
    assert resp.data.due == 3 and resp.data.results == [] and "switched off" in resp.message
    assert h.lanes_released == [(NOW, NOW + svc.RETRY)] and h.lane_runs == []


@pytest.mark.unit
def test_a_named_run_takes_the_named_rows_and_lanes_and_puts_back_the_rest(h, monkeypatch):
    """cron-runner's due events name the rows (migration 0069): the claim gets the ids, not the limit's
    scan, the lanes decide by id, and named rows not claimed go back on the bus."""
    arrange_day_before(h)
    asked, requeued = [], []
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): asked.append((ids, lane_ids)) or [row()])
    monkeypatch.setattr(svc, "_requeue", lambda now, ids, claimed: requeued.append((ids, claimed)) or 1)
    h.lanes_requeued = 2
    resp = run(svc.ScheduledPickupService.execute_due(
        PickupExecuteReq(limit=4, now=NOW, pickup_ids=[1, 5], lane_ids=[7])))
    assert asked == [([1, 5], [7])] and h.lane_runs == [(NOW, 4, [7])]
    assert requeued == [([1, 5], {1})]                                  # 5 was not claimed: back on the bus
    assert resp.data.due == 1 and resp.data.requeued == 3


@pytest.mark.unit
def test_a_hand_run_names_nothing_and_puts_nothing_back(h, monkeypatch):
    asked = []
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): asked.append((ids, lane_ids)) or [])
    monkeypatch.setattr(svc, "_requeue", lambda *a: pytest.fail("a hand run names nothing"))
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(limit=4, now=NOW)))
    assert asked == [(None, [])] and h.lane_runs == [(NOW, 4)] and resp.data.requeued == 0


@pytest.mark.unit
def test_writes_off_put_named_rows_not_due_back_before_pushing_the_due_ones(h, monkeypatch):
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    order = []
    monkeypatch.setattr(svc, "_requeue", lambda now, ids, claimed: order.append(("requeue", ids)) or 1)
    monkeypatch.setattr(svc, "_release_due",
                        lambda now, until, ids=None, lane_ids=(): order.append(("release", ids, lane_ids)) or 2)
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(now=NOW, pickup_ids=[3], lane_ids=[7])))
    assert order == [("requeue", [3]), ("release", [3], [7])]          # the named work only, not every due row
    assert h.lane_requeues == [([7], False)]                            # a due lane is the release's
    assert h.lanes_released == [(NOW, NOW + svc.RETRY, [7])]
    assert resp.data.due == 2 and resp.data.requeued == 1


@pytest.mark.unit
def test_a_named_run_makes_the_switches_of_the_teammates_its_lanes_brought_along(h, monkeypatch):
    """A named lane's team decides all its due lanes at once: a teammate's switch is due now, and this
    run makes it rather than leaving it for the event its insert records."""
    asked = []
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): asked.append((ids, lane_ids)) or [])
    monkeypatch.setattr(svc, "_requeue", lambda now, ids, claimed: 0)
    h.lanes_claimed = [7, 8]                                            # 8: the named lane's teammate
    run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(now=NOW, pickup_ids=[3], lane_ids=[7])))
    assert asked == [([3], [7, 8])]


@pytest.mark.unit
def test_the_run_makes_the_lane_decisions_first_and_reports_their_notices(h, monkeypatch):
    order = []
    notice = LaneNotice(lane_id=7, team_id=21, user_id=11, notify="email", action="paused", reason="holder_gone",
                        holder=svc.ScheduledPickupPlayer(player_id=EDWARDS, name="Anthony Edwards"))
    h.lane_notices = [notice]
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): order.append("claim") or [])
    real = StreamLaneService.decide_due

    async def decide(now, limit, ids=None):
        order.append("lanes")
        return await real(now, limit, ids)
    monkeypatch.setattr(StreamLaneService, "decide_due", staticmethod(decide))
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(limit=4, now=NOW)))
    assert order == ["lanes", "claim"] and h.lane_runs == [(NOW, 4)]
    assert resp.data.lanes == [notice]


@pytest.mark.unit
def test_a_lane_pickups_result_carries_the_lane(h, monkeypatch):
    arrange_day_before(h)
    seen = []

    async def noted(r, status, reason, detail, now):
        seen.append((r.id, status))
        return PickupLane(lane_id=7, notify="desk", why="as_projected")
    monkeypatch.setattr(StreamLaneService, "note_pickup_settled", staticmethod(noted))
    result = execute(h, row(lane_id=7))
    assert result.outcome == "executed" and seen == [(1, "executed")]
    assert (result.lane.lane_id, result.lane.notify) == (7, "desk")
    # A user's own pickup tells no lane.
    seen.clear()
    arrange_day_before(h)
    assert execute(h, row(lane_id=None)).lane is None and seen == []


@pytest.mark.unit
@pytest.mark.parametrize("lane_status", ["paused", "ended"])
def test_a_lane_pickup_whose_lane_is_no_longer_active_is_cancelled_unsent(h, monkeypatch, lane_status):
    arrange_day_before(h)
    monkeypatch.setattr(StreamLaneService, "note_pickup_settled", staticmethod(lambda *args: _none()))
    h.lane_status = lane_status
    assert execute(h, row(lane_id=7)) is None
    assert h.settled == [(1, {"status": "cancelled", "reason": f"lane_{lane_status}"})]
    assert h.txn_calls == [] and h.reads == []
    # A write already out is still confirmed from the board, whatever the lane did since.
    h.settled.clear()
    r = execute(h, row(lane_id=7, audit_id=41))
    assert (r.outcome, r.reason) == ("failed", "interrupted")


async def _none():
    return None


@pytest.mark.unit
def test_a_broken_row_is_deferred_and_the_batch_continues(h, monkeypatch):
    arrange_day_before(h)
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): [row(team_id=99), row(id=2)])

    def load_team(team_id, user_id):
        if team_id == 99:
            raise RuntimeError("db hiccup")
        return h.team
    monkeypatch.setattr(svc, "_load_team_for_job", load_team)

    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(now=NOW)))
    outcomes = [(r.pickup_id, r.outcome) for r in resp.data.results]
    assert outcomes == [(1, "deferred"), (2, "executed")]
    assert h.deferred[0][2:] == ("error", "db hiccup")


@pytest.mark.unit
def test_a_row_over_its_attempt_budget_is_reported_failed_without_an_attempt(h, monkeypatch):
    spent = row(status="failed", reason="max_attempts", detail="in_progress", attempts=svc.MAX_ATTEMPTS,
                next_attempt_at=None)                  # settled by the claim
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): [spent])
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(now=NOW)))
    (r,) = resp.data.results
    assert (r.pickup_id, r.outcome, r.reason, r.detail) == (1, "failed", "max_attempts", "in_progress")
    assert h.reads == [] and h.txn_calls == [] and h.settled == [] and h.deferred == []


@pytest.mark.unit
def test_a_row_that_stopped_being_the_runs_is_not_reported(h, monkeypatch):
    arrange_day_before(h)
    h.pool = {}                                  # the attempt would settle it skipped ...
    h.held = False                               # ... but a cancel or a later claim got there first
    monkeypatch.setattr(svc, "_claim_due", lambda now, limit, ids=None, lane_ids=(): [row()])
    resp = run(svc.ScheduledPickupService.execute_due(PickupExecuteReq(now=NOW)))
    assert resp.data.due == 1 and resp.data.results == []


# ---- schedule -----------------------------------------------------------------------------


@pytest.fixture
def scheduling(h, monkeypatch):
    h.windows = []
    h.inserted = []

    def window_for(nba_date):
        h.windows.append(nba_date)
        return svc.AttemptWindow(not_before_at=NOW, deadline_at=DEADLINE, rule="first_tip_prev")

    def insert(**fields):
        h.inserted.append(fields)
        return SimpleNamespace(id=7, team_id=fields["team"], user_id=fields["user"], attempts=0, next_attempt_at=None,
                               reason=None, detail=None, audit_id=None, lineup_audit_id=None, seated_slot_id=None,
                               executed_at=None, **{k: v for k, v in fields.items() if k not in ("team", "user")})

    monkeypatch.setattr(svc, "_window_for", window_for)
    monkeypatch.setattr(svc, "_insert_pickup", insert)
    # The lineup reader maps an ESPN day through the season calendar; pin it to 2026-27 here.
    from services import schedule_service
    monkeypatch.setattr(schedule_service, "date_for_espn_scoring_period",
                        lambda period, season=None: date(2026, 10, 20) + timedelta(days=int(period) - 1))
    h.boards = {None: state([player(JOKIC, "Nikola Jokic", UT, game=True, started=True),
                             player(EDWARDS, "Anthony Edwards", BE, team="MIN", locked=True)])}
    h.pool = {KAWHI: pool(locked=True)}
    return h


def schedule(req):
    return run(svc.ScheduledPickupService.schedule(TEAM, LEAGUE, req))


@pytest.mark.unit
def test_schedule_stores_the_row_ignoring_todays_locks(scheduling):
    h = scheduling
    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))

    f = h.inserted[0]
    assert (f["team"], f["user"], f["add_player_id"], f["drop_player_id"]) == (21, 11, KAWHI, EDWARDS)
    assert (f["add_name"], f["add_team"], f["drop_name"], f["drop_team"]) == ("Kawhi Leonard", "LAC", "Anthony Edwards", "MIN")
    assert (f["scoring_period_id"], f["nba_date"], f["not_before_at"], f["deadline_at"]) == (3, DAY_D, NOW, DEADLINE)
    assert h.windows == [DAY_D]
    assert resp.data.id == 7 and resp.data.status == "pending" and resp.data.add.name == "Kawhi Leonard"
    assert resp.data.drop.player_id == EDWARDS and "scheduled for ESPN day 3" in resp.message


@pytest.mark.unit
def test_schedule_refuses_to_drop_a_stream_lanes_holder(scheduling):
    scheduling.lane_holders = {EDWARDS}
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert exc.value.data["reason"] == "drop_is_lane_holder" and scheduling.inserted == []


@pytest.mark.unit
def test_schedule_accepts_a_player_on_waivers_and_an_open_seat(scheduling):
    h = scheduling
    h.pool = {KAWHI: pool(status="WAIVERS")}
    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=5))
    assert resp.data.drop is None and h.windows == [date(2026, 10, 24)]


@pytest.mark.unit
def test_schedule_refuses_an_add_the_leagues_limit_leaves_no_room_for(scheduling):
    h = scheduling
    h.boards = {None: h.boards[None].model_copy(update={"acquisitions": limits(matchup_used=4)})}
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert exc.value.data["reason"] == "acquisition_limit" and "4 of 4" in exc.value.message
    assert h.inserted == []
    # A day in the next matchup may still count there.
    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=8))
    assert resp.data.status == "pending"


@pytest.mark.unit
def test_schedule_refuses_today_and_the_past(scheduling):
    for day in (2, 1):
        with pytest.raises(svc.ScheduledPickupInvalid) as exc:
            schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=day))
        assert exc.value.data["reason"] == "not_future"
    assert scheduling.inserted == []


@pytest.mark.unit
def test_schedule_refuses_a_day_past_the_season(scheduling):
    with pytest.raises(BadRequestError) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=168))
    assert exc.value.error_code == "SCORING_PERIOD_OUT_OF_RANGE"


@pytest.mark.unit
@pytest.mark.parametrize("req,reason", [
    (SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EMBIID, scoring_period_id=3), "drop_not_on_roster"),
    (SchedulePickupReq(add_player_id=JOKIC, scoring_period_id=3), "add_already_on_roster"),
    (SchedulePickupReq(add_player_id=KAWHI, drop_player_id=KAWHI, scoring_period_id=3), "same_player"),
])
def test_schedule_translates_the_boards_refusals(scheduling, req, reason):
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(req)
    assert exc.value.data["reason"] == reason


@pytest.mark.unit
def test_schedule_refuses_a_player_on_another_team_or_unknown(scheduling):
    h = scheduling
    h.pool = {KAWHI: pool(status="ONTEAM", on_team=4)}
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))
    assert exc.value.data["reason"] == "add_not_available"
    h.pool = {}
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))
    assert exc.value.data["reason"] == "add_not_found"


@pytest.mark.unit
def test_schedule_checks_an_ai_chip_before_storing_and_marks_it_sent_after(scheduling, monkeypatch):
    from core.errors import AppError
    from services.ai import proposals
    h = scheduling
    seen = SimpleNamespace(for_send=[], sent=[], refuse=None)

    async def for_send(proposal_id, user_id, team_id, *, kind, add, drop, scoring_period_id=None, now=None):
        seen.for_send.append((proposal_id, user_id, team_id, kind, add, drop, scoring_period_id, len(h.inserted)))
        if seen.refuse:
            raise seen.refuse

    async def mark_sent(proposal_id, *, audit_id=None, pickup_id=None, now=None):
        seen.sent.append((proposal_id, audit_id, pickup_id))
    monkeypatch.setattr(proposals, "for_send", for_send)
    monkeypatch.setattr(proposals, "mark_sent", mark_sent)

    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3, proposal_id=31))

    assert resp.data.id == 7
    assert seen.for_send == [(31, 11, 21, "scheduled", KAWHI, EDWARDS, 3, 0)]     # checked before the row was stored
    assert seen.sent == [(31, None, 7)]

    seen.refuse = AppError("AI_PROPOSAL_MISMATCH", "The move being sent is not the one this chip proposes", status_code=422)
    with pytest.raises(AppError):
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3, proposal_id=31))
    assert len(h.inserted) == 1 and len(seen.sent) == 1

    schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert len(seen.for_send) == 2 and len(seen.sent) == 1 and len(h.inserted) == 2


@pytest.mark.unit
def test_schedule_surfaces_a_duplicate_as_409(scheduling, monkeypatch):
    def dup(**fields):
        raise svc.ScheduledPickupDuplicate()
    monkeypatch.setattr(svc, "_insert_pickup", dup)
    with pytest.raises(svc.ScheduledPickupDuplicate):
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))


@pytest.mark.unit
def test_schedule_gates(scheduling, monkeypatch):
    h = scheduling
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", False)
    with pytest.raises(editor.RosterWriteDisabled):
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))
    monkeypatch.setattr(svc.settings, "roster_writes_enabled", True)
    yahoo = LEAGUE.model_copy(update={"provider": FantasyProvider.YAHOO})
    with pytest.raises(editor.RosterWriteBlocked):
        run(svc.ScheduledPickupService.schedule(TEAM, yahoo, SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3)))
    h.boards[None] = state([], can_write=False, reason="not_team_owner")
    with pytest.raises(editor.RosterWriteBlocked) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))
    assert exc.value.data == {"reason": "not_team_owner"}


# ---- list / cancel --------------------------------------------------------------------------


@pytest.mark.unit
def test_list_splits_pending_from_recent_and_resolves_nba_ids(h, monkeypatch):
    rows = [row(id=1, status="pending", nba_date=date(2026, 10, 25), lane_id=7),
            row(id=2, status="pending", nba_date=date(2026, 10, 23)),
            row(id=3, status="executed", updated_at=NOW - timedelta(days=1), seated_slot_id=UT, audit_id=9)]
    monkeypatch.setattr(svc, "_list_pickups", lambda team_id, since: rows)
    monkeypatch.setattr(svc, "_nba_ids", lambda rows: {KAWHI: 1627, EDWARDS: 1630})
    resp = run(svc.ScheduledPickupService.list_for_team(TEAM))
    assert [p.id for p in resp.data.pending] == [2, 1]
    assert [p.id for p in resp.data.recent] == [3]
    assert resp.data.recent[0].seated_slot == "UT" and resp.data.recent[0].add.nba_player_id == 1627
    assert [p.lane_id for p in resp.data.pending] == [None, 7]       # a stream lane's pickup says so


@pytest.mark.unit
def test_cancel_outcomes(h, monkeypatch):
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("pending", row(status="cancelled")))
    resp = run(svc.ScheduledPickupService.cancel(TEAM, 1))
    assert resp.data.status == "cancelled"

    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("executed", row(status="executed")))
    with pytest.raises(svc.ScheduledPickupNotPending) as exc:
        run(svc.ScheduledPickupService.cancel(TEAM, 1))
    assert exc.value.data["status"] == "executed"

    held = row(status="pending", reason="in_progress")
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("in_progress", held))
    with pytest.raises(svc.ScheduledPickupInProgress) as exc:
        run(svc.ScheduledPickupService.cancel(TEAM, 1))
    assert exc.value.status_code == 409 and exc.value.data["status"] == "pending"
    assert exc.value.data["pickup"]["reason"] == "in_progress"

    from core.errors import NotFoundError
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: None)
    with pytest.raises(NotFoundError):
        run(svc.ScheduledPickupService.cancel(TEAM, 1))


@pytest.mark.unit
def test_dimes_cancel_chip_is_checked_as_this_pickup_first_and_marked_sent_once_cancelled(h, monkeypatch):
    from core.errors import ConflictError
    from services.ai import proposals, steering as ai_steering
    asked, sent, refuse = [], [], []

    async def for_apply(proposal_id, user_id, team_id, kind, **match):
        asked.append((proposal_id, user_id, team_id, kind, match))
        if refuse:
            raise refuse[0]
        return SimpleNamespace(id=proposal_id)

    async def mark_sent(proposal_id, **kw):
        sent.append((proposal_id, kw))
    monkeypatch.setattr(ai_steering, "for_apply", for_apply)
    monkeypatch.setattr(proposals, "mark_sent", mark_sent)
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("pending", row(status="cancelled")))
    run(svc.ScheduledPickupService.cancel(TEAM, 1, 41))
    assert asked == [(41, 11, 21, "cancel_pickup", {"pickup_id": 1})] and sent == [(41, {"pickup_id": 1})]

    # Refused, nothing is cancelled; already made, the chip stays as it was
    cancelled = []
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: cancelled.append(pickup_id))
    refuse.append(ConflictError("AI_PROPOSAL_NOT_PENDING", "Already sent"))
    with pytest.raises(ConflictError):
        run(svc.ScheduledPickupService.cancel(TEAM, 1, 41))
    assert cancelled == []
    refuse.clear()
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("executed", row(status="executed")))
    with pytest.raises(svc.ScheduledPickupNotPending):
        run(svc.ScheduledPickupService.cancel(TEAM, 1, 41))
    assert len(sent) == 1


# ---- the Restate pilot: a pilot team's pickups are commands to the Pickup object ----------------


@pytest.fixture
def in_flows(scheduling, monkeypatch):
    """A pilot team with RESTATE_INGRESS_URL set: the Pickup object stores and cancels (faked here)."""
    from services import pickup_flow
    h = scheduling
    h.flow_writes, h.flow_cancels, h.cancel_outcome = [], [], "cancelled"
    monkeypatch.setattr(svc.settings, "restate_ingress_url", "http://restate:8080")

    async def flow_schedule(req):
        h.flow_writes.append(req)
        return svc.to_schema(row(id=8, attempts=0, next_attempt_at=None, scoring_period_id=req.scoring_period_id,
                                 add_player_id=req.add_player_id, drop_player_id=req.drop_player_id))

    async def flow_cancel(team_id, pickup_id):
        h.flow_cancels.append((team_id, pickup_id))
        status = "cancelled" if h.cancel_outcome == "cancelled" else "executed"
        pickup = None if h.cancel_outcome == "not_found" else svc.to_schema(row(id=pickup_id, status=status))
        return pickup_flow.PickupStepAnswer(outcome=h.cancel_outcome, pickup=pickup)

    monkeypatch.setattr(pickup_flow, "schedule", flow_schedule)
    monkeypatch.setattr(pickup_flow, "cancel", flow_cancel)
    return h


@pytest.mark.unit
def test_a_pilot_teams_pickup_is_stored_by_the_pickup_object_not_inserted(in_flows):
    h = in_flows
    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert h.inserted == []
    (req,) = h.flow_writes
    assert (req.user_id, req.team_id, req.add_player_id, req.drop_player_id) == (11, 21, KAWHI, EDWARDS)
    assert (req.add_name, req.drop_name, req.nba_date, req.not_before_at, req.deadline_at) == (
        "Kawhi Leonard", "Anthony Edwards", DAY_D, NOW, DEADLINE)
    assert req.made_by_autopilot is False
    assert resp.data.id == 8 and "scheduled for ESPN day 3" in resp.message


@pytest.mark.unit
def test_other_teams_and_an_unset_ingress_url_insert_as_before(in_flows, monkeypatch):
    h = in_flows
    other = SimpleNamespace(**{**vars(TEAM), "team_id": 23})      # Lvl. 3 Goblins: not in the pilot
    run(svc.ScheduledPickupService.schedule(other, LEAGUE, SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3)))
    monkeypatch.setattr(svc.settings, "restate_ingress_url", None)
    schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))
    assert h.flow_writes == [] and [f["team"] for f in h.inserted] == [23, 21]


@pytest.mark.unit
def test_a_flow_duplicate_surfaces_as_409(in_flows, monkeypatch):
    from services import pickup_flow

    async def dup(req):
        raise svc.ScheduledPickupDuplicate()
    monkeypatch.setattr(pickup_flow, "schedule", dup)
    with pytest.raises(svc.ScheduledPickupDuplicate):
        schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3))


@pytest.mark.unit
def test_a_row_the_pickup_object_times_is_cancelled_through_it(in_flows, monkeypatch):
    from core.errors import NotFoundError
    h = in_flows
    h.timed_by = "restate"
    monkeypatch.setattr(svc, "_cancel_pickup", lambda *a: pytest.fail("cancelled around the Pickup object"))
    resp = run(svc.ScheduledPickupService.cancel(TEAM, 5))
    assert h.flow_cancels == [(21, 5)] and resp.data.status == "cancelled" and "cancelled" in resp.message
    h.cancel_outcome = "not_pending"
    with pytest.raises(svc.ScheduledPickupNotPending) as exc:
        run(svc.ScheduledPickupService.cancel(TEAM, 5))
    assert exc.value.data["status"] == "executed"
    h.cancel_outcome = "in_progress"
    with pytest.raises(svc.ScheduledPickupInProgress):
        run(svc.ScheduledPickupService.cancel(TEAM, 5))
    h.cancel_outcome = "not_found"
    with pytest.raises(NotFoundError):
        run(svc.ScheduledPickupService.cancel(TEAM, 5))


@pytest.mark.unit
def test_with_the_pilot_switched_off_a_row_the_object_timed_is_cancelled_here(in_flows, monkeypatch):
    h = in_flows
    h.timed_by = "restate"     # stored while the pilot was on; RESTATE_INGRESS_URL removed since
    monkeypatch.setattr(svc.settings, "restate_ingress_url", None)
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("pending", row(status="cancelled")))
    resp = run(svc.ScheduledPickupService.cancel(TEAM, 5))
    assert resp.data.status == "cancelled" and h.flow_cancels == []   # its timer later finds it cancelled


@pytest.mark.unit
def test_a_row_its_due_events_time_is_cancelled_here_even_on_a_pilot_team(in_flows, monkeypatch):
    h = in_flows     # h.timed_by stays "events": a pickup stored before the pilot, or a stream lane's
    monkeypatch.setattr(svc, "_cancel_pickup", lambda team_id, pickup_id, now: ("pending", row(status="cancelled")))
    resp = run(svc.ScheduledPickupService.cancel(TEAM, 1))
    assert resp.data.status == "cancelled" and h.flow_cancels == []


@pytest.mark.unit
def test_attempt_claimed_reports_a_spent_row_and_defers_a_crash(h, monkeypatch):
    spent = row(status="failed", reason="max_attempts", detail="espn_busy", attempts=6)
    result = run(svc.ScheduledPickupService.attempt_claimed(spent, NOW))
    assert (result.outcome, result.reason, result.detail) == ("failed", "max_attempts", "espn_busy")
    assert h.reads == []

    async def boom(row, now):
        raise RuntimeError("the board read blew up")
    monkeypatch.setattr(svc.ScheduledPickupService, "_execute_one", staticmethod(boom))
    run(svc.ScheduledPickupService.attempt_claimed(row(), NOW))
    assert [(d[0], d[2]) for d in h.deferred] == [(1, "error")] and "blew up" in h.deferred[0][3]


# ---- the manual route is untouched ----------------------------------------------------------


@pytest.mark.unit
def test_the_manual_transaction_still_audits_as_manual_and_refuses_locks(h, monkeypatch):
    monkeypatch.setattr(txn, "_now", lambda: datetime(2026, 10, 21, 15, 0, tzinfo=timezone.utc))   # Wed 11 AM, before the tip
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT), player(EDWARDS, "Anthony Edwards", BE, team="MIN", locked=True)])
    from schemas.roster_transaction import RosterTransactionReq
    with pytest.raises(txn.RosterTransactionInvalid) as exc:
        run(txn.RosterTransactionService.apply(TEAM, LEAGUE, RosterTransactionReq(
            add_player_id=KAWHI, drop_player_id=EDWARDS, expected_scoring_period_id=2, roster_version="v1")))
    assert exc.value.data["reason"] == "drop_locked"
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT)])
    run(txn.RosterTransactionService.apply(TEAM, LEAGUE, RosterTransactionReq(
        add_player_id=KAWHI, expected_scoring_period_id=2, roster_version="v1")))
    assert h.audits[0]["source"] == "manual"


@pytest.mark.unit
def test_after_the_tip_the_manual_add_is_the_executors_next_day_swap(h, monkeypatch):
    """The same swap made by hand after Wednesday's first tip: sent now, today's locks aside, and
    checked on Thursday's board, as the executor's day-before attempt is."""
    monkeypatch.setattr(txn, "_now", lambda: NOW)
    monkeypatch.setattr(txn, "_lane_holders", lambda team_id: set())
    monkeypatch.setattr(txn, "_scheduled_drop", lambda team_id, player_id: None)
    arrange_day_before(h, drop_game=True, drop_started=True)
    from schemas.roster_transaction import RosterTransactionReq
    resp = run(txn.RosterTransactionService.apply(TEAM, LEAGUE, RosterTransactionReq(
        add_player_id=KAWHI, drop_player_id=EDWARDS, expected_scoring_period_id=2, roster_version="v1")))
    assert resp.data.verified is True and resp.data.counts_from == "2026-10-22"
    assert resp.data.lineup.scoring_period_id == 2 and h.txn_calls[0]["scoring_period_id"] == 2
    assert h.audits[0]["source"] == "manual" and h.updates[-1][1] == "applied"


# ---- the roster lock -------------------------------------------------------------------------


@pytest.mark.unit
def test_a_drop_protected_since_scheduling_becomes_add_only_with_a_seat_free(h, protect):
    """Protecting cancels the pickup; this is one an attempt had claimed at that moment."""
    arrange_day_before(h)                                    # Jokic and Edwards: 2 of 4 seats
    protect({21: [EDWARDS]})
    r = execute(h)
    assert (r.outcome, r.reason) == ("executed", "drop_protected")
    assert h.txn_calls[0]["drop_player_id"] is None and h.txn_calls[0]["add_player_id"] == KAWHI


@pytest.mark.unit
def test_a_protected_drop_without_a_seat_is_skipped_and_nothing_is_sent(h, protect):
    arrange_day_before(h)
    h.boards[None] = state([player(JOKIC, "Nikola Jokic", UT), player(EDWARDS, "Anthony Edwards", BE, team="MIN"),
                            player(3, "Three", BE), player(4, "Four", BE)])             # 4 of 4 seats
    protect({21: [EDWARDS]})
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "drop_protected") and h.txn_calls == [] and h.audits == []


@pytest.mark.unit
def test_a_stream_lanes_switch_never_drops_a_protected_holder(h, protect, monkeypatch):
    """An add alone would leave the lane's spot to no one: skipped, and the lane ends at its next decision."""
    arrange_day_before(h)
    protect({21: [EDWARDS]})
    monkeypatch.setattr(StreamLaneService, "note_pickup_settled",
                        staticmethod(lambda *a, **k: asyncio.sleep(0, result=None)))
    r = execute(h, row(lane_id=7))
    assert (r.outcome, r.reason) == ("skipped", "drop_protected") and h.txn_calls == []
    assert r.detail == "Anthony Edwards is protected: unprotect him in the Week desk to drop him"


@pytest.mark.unit
def test_a_drop_whose_protection_cant_be_read_waits(h, monkeypatch):
    from services import roster_protection

    async def down(team_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(roster_protection, "ids", down)
    arrange_day_before(h)
    assert execute(h).outcome == "deferred"
    assert [d[2] for d in h.deferred] == ["protections_unread"] and h.txn_calls == []


@pytest.mark.unit
def test_a_drop_protected_under_the_attempt_is_refused_before_espn_and_never_marked_sent(h, monkeypatch):
    """Protected between this attempt's own check and the write: the write chain's check refuses it
    before the in-flight mark, so the row settles skipped instead of waiting on a write that never left."""
    from services import roster_protection
    reads = []

    async def protected_on_the_second_read(team_id):
        reads.append(team_id)
        return frozenset() if len(reads) == 1 else frozenset({EDWARDS})
    monkeypatch.setattr(roster_protection, "ids", protected_on_the_second_read)
    arrange_day_before(h)
    r = execute(h)
    assert (r.outcome, r.reason) == ("skipped", "drop_protected")
    assert h.txn_calls == [] and h.marked == [] and h.updates[0][1] == "failed"


@pytest.mark.unit
def test_a_drop_protected_while_the_send_is_claimed_is_still_never_sent(h, monkeypatch):
    """Protected after the write chain's first check, while the in-flight mark was being taken
    (protecting finds the pickup held, so it can't cancel it): the check after the mark refuses
    it, nothing reaches ESPN, and settling skipped clears the mark."""
    from services import roster_protection
    reads = []

    async def protected_from_the_third_read(team_id):
        reads.append(team_id)
        return frozenset() if len(reads) <= 2 else frozenset({EDWARDS})
    monkeypatch.setattr(roster_protection, "ids", protected_from_the_third_read)
    arrange_day_before(h)
    r = execute(h)
    assert len(reads) == 3                       # the attempt's check, then one each side of the mark
    assert (r.outcome, r.reason) == ("skipped", "drop_protected")
    assert h.txn_calls == [] and len(h.marked) == 1
    assert h.settled[0][1]["status"] == "skipped" and h.settled[0][1]["audit_id"] is None
    assert h.updates[0][1] == "failed" and h.updates[0][3].startswith("not_sent: Anthony Edwards is protected")


@pytest.mark.unit
def test_schedule_refuses_to_drop_a_protected_player(scheduling, protect):
    protect({21: [EDWARDS]})
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert exc.value.data["reason"] == "drop_protected" and scheduling.inserted == []
    assert exc.value.message == "Anthony Edwards is protected: unprotect him in the Week desk to drop him"
