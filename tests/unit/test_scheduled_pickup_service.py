"""
services.moves.scheduled_pickup_service without ESPN, the writer or Postgres: boards come
from a dict keyed by the day asked for (None = today), the pool from a dict, both
writer calls from queues, and every repository function is an in-memory fake —
the roster-transaction harness, plus the day-D board and the lineup writer the seat
step needs.

Covers scheduling (gates, bounds, locks and waivers ignored, the window, duplicates),
the attempt's branches (executed on D-1 as FUTURE_ROSTER and on D as ROSTER, the
seat step, a lane's pickup taking an idle starter's slot, every deferral and every settled
outcome), and a claimed row's attempt as the Pickup flow's step makes it. The flow itself is
tests/unit/test_pickup_flow.py's.
"""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from cv_core.errors import BadRequestError
from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import AcquisitionState, LineupPlayer, LineupState
from schemas.scheduled_pickup import PickupLane, SchedulePickupReq
from services.numbers import fantasy_client
from services.clients import fantasy_writer_client
from services.moves import move_door
from services.steps import pickup_flow
from services.moves import lineup_editor_service as editor
from services.moves import roster_transaction_service as txn
from services.moves import scheduled_pickup_service as svc
from services.moves.automation_settings import AutomationSettings
from services.moves.day_plan import DayPlan
from services.leagues import espn_claims
from services.leagues.espn_service import EspnService, PoolEntry
from services.clients.fantasy_writer_client import FantasyWriterAuthRejected, FantasyWriterRejected, FantasyWriterUnavailable, WriterResult
from services.leagues.lineup_planner import Move, Plan
from services.leagues.lineup_read_service import LineupReadService
from services.moves.stream_lane_service import StreamLaneService

PG, UT, BE, IR = 0, 11, 12, 13
COUNTS = {"0": 1, "11": 1, "12": 2, "13": 1}          # 4 non-IR seats
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=552315826, team_name="GloatingSoap369", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=1)
TEAM = SimpleNamespace(team_id=21, user_id=11, league_info_json="{}", league_id=None, league=None)
JOKIC, EDWARDS, KAWHI, EMBIID, WEMBY = 3112335, 4594268, 6450, 3059318, 5104157
CLAIM = "11111111-2222-4333-8444-555555555555"              # ESPN's id for a waiver claim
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
                seated_slot_id=None, created_at=NOW - timedelta(days=1), updated_at=NOW, executed_at=None,
                start_over_idle=False, claim_on_waivers=False, claim_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def h(monkeypatch):
    h = SimpleNamespace(boards={}, after_txn={}, after_lineup={}, reads=[], pool={}, pool_calls=[],
                        txn=[], txn_calls=[], lineup=[], lineup_calls=[], audits=[], updates=[],
                        settled=[], deferred=[], deferred_audit_ids=[], marked=[], team=(LEAGUE, dict(COUNTS)),
                        claims=[], claim_reads=[], claim=[], claim_calls=[], claims_sent={}, claims_over=[], claims_taken=[], unmarked=[],
                        claim_ids=[], held=True, settle_crashes=False, lane_holders=set(), lane_status="active",
                        auto_lineup=True, starts=(), planned=[])

    async def fake_read(team_id, league_info, *, fallback_slot_counts=None, now=None, scoring_period_id=None,
                        with_values=True, league_now=None):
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

    def fake_claim_write(kind):
        async def write(payload):
            h.claim_calls.append((kind, payload))
            nxt = h.claim.pop(0) if h.claim else WriterResult(True, 200, 200, "{}", claim_id=CLAIM if kind == "claim" else None)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return write

    async def fake_claims(league_info, espn_team_id, *, scoring_period_id=None):
        h.claim_reads.append((espn_team_id, scoring_period_id))
        nxt = h.claims.pop(0) if len(h.claims) > 1 else h.claims[0]      # the last answer stands
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def claim_sent(audit_id):
        made = [a for a in h.audits if a["kind"] == "claim"]
        if made and audit_id == len(h.audits):
            who = {m["action"]: m["player_id"] for m in made[-1]["moves"]}
            return who["add"], who.get("drop")
        return h.claims_sent.get(audit_id)

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def audit_insert(user_id, team_id, nba_date, period, source, moves, key, *, kind, trigger_player_id):
        h.audits.append({"team_id": team_id, "nba_date": nba_date, "period": period, "source": source,
                         "moves": moves, "key": key, "kind": kind})
        return len(h.audits)

    def audit_update(audit_id, status, *, provider_status=None, error=None):
        h.updates.append((audit_id, status, provider_status, error))

    async def fake_plan(board, league_info, **asked):
        h.planned.append((board, asked))
        if isinstance(h.starts, Exception):
            raise h.starts
        return DayPlan(reaction=Plan(moves=tuple(h.starts), unfilled=(), summary=""))

    async def fake_verdicts(board, day, *, context=None):
        return {202681: ("out", None)}

    monkeypatch.setattr(svc.day_plan, "plan", fake_plan)
    monkeypatch.setattr(svc, "board_verdicts", fake_verdicts)

    # The fenced writes apply while `h.held` (the row is still this attempt's claim).
    def settle_row(pickup_id, attempts, now, **fields):
        if h.settle_crashes:
            raise RuntimeError("the worker died")
        h.settled.append((pickup_id, fields))
        return h.held

    def defer_row(pickup_id, attempts, now, when, reason, detail, audit_id, claim_id=None):
        h.deferred.append((pickup_id, when, reason, detail))
        h.deferred_audit_ids.append(audit_id)
        h.claim_ids.append(claim_id)
        return h.held

    def unmark(pickup_id, attempts, now):
        h.unmarked.append(pickup_id)
        return h.held

    def mark_in_flight(pickup_id, attempts, audit_id, now, lease_until):
        h.marked.append((pickup_id, attempts, audit_id, lease_until, len(h.txn_calls)))
        return h.held

    monkeypatch.setattr(LineupReadService, "read", staticmethod(fake_read))
    monkeypatch.setattr(EspnService, "get_player_pool_entries", staticmethod(fake_pool))
    monkeypatch.setattr(fantasy_writer_client, "apply_transaction", fake_txn)
    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", fake_lineup)
    monkeypatch.setattr(fantasy_writer_client, "apply_claim", fake_claim_write("claim"))
    monkeypatch.setattr(fantasy_writer_client, "cancel_claim", fake_claim_write("cancel"))
    monkeypatch.setattr(espn_claims, "read", fake_claims)
    for module in (svc, txn, editor, move_door):
        monkeypatch.setattr(module, "run_db", direct_run_db)
    monkeypatch.setattr(move_door, "_note", audit_insert)
    monkeypatch.setattr(move_door, "_took", lambda audit_id, provider_status: None)
    monkeypatch.setattr(move_door, "_settle", audit_update)
    monkeypatch.setattr(svc, "_load_team_for_job", lambda team_id, user_id: h.team)
    monkeypatch.setattr(svc, "_settle_row", settle_row)
    monkeypatch.setattr(svc, "_defer_row", defer_row)
    monkeypatch.setattr(svc, "_mark_in_flight", mark_in_flight)
    monkeypatch.setattr(svc, "_claim_sent", claim_sent)
    monkeypatch.setattr(svc, "_claim_over", lambda audit_id, why: h.claims_over.append((audit_id, why)))
    monkeypatch.setattr(svc, "_claim_taken", h.claims_taken.append)
    monkeypatch.setattr(svc, "_unmark", unmark)
    monkeypatch.setattr(svc, "_lane_holders", lambda team_id: h.lane_holders)   # no lane unless a test sets one
    monkeypatch.setattr(svc, "_lane_status", lambda lane_id: h.lane_status)
    monkeypatch.setattr(svc, "_automation", lambda user_id, team_id: AutomationSettings(
        alerts=True, auto_lineup=h.auto_lineup, minutes_before=90))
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
    `committed_under` is the automation the pickup's chip was committed under (None: no action on record), and
    `approved_at` when the user approved it, for one from their ask."""
    from services.dime import acting
    d = SimpleNamespace(pilot=SimpleNamespace(team_id=21, user_id=11, ai_rows=["daily_actions"], autopilot=False,
                                              restore=None, paused_at=None, paused_by=None, paused_reason=None),
                        committed_under=None, approved_at=None, asked=[])

    async def autopilot_row(team_id):
        return d.pilot

    async def committed_under(pickup_id):
        d.asked.append(pickup_id)
        return d.committed_under, d.approved_at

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
@pytest.mark.parametrize("pilot", ["none", "paused before", "nothing at AI"])
def test_a_pickup_the_user_approved_on_an_ask_waits_for_no_automation(h, dime, pilot):
    arrange_day_before(h)
    dime.committed_under, dime.approved_at = "ask", NOW - timedelta(hours=6)
    dime.pilot.ai_rows = []
    if pilot == "none":
        dime.pilot = None
    elif pilot == "paused before":
        dime.pilot.paused_at = NOW - timedelta(days=3)
    assert execute(h, row(made_by_autopilot=True)).outcome == "executed"


@pytest.mark.unit
def test_a_pause_since_stops_a_pickup_the_user_approved(h, dime):
    arrange_day_before(h)
    dime.committed_under, dime.approved_at = "ask", NOW - timedelta(hours=6)
    dime.pilot.paused_at = NOW - timedelta(hours=1)
    r = execute(h, row(made_by_autopilot=True))
    assert (r.outcome, r.reason) == ("skipped", "dime_paused") and h.txn_calls == []


@pytest.mark.unit
@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("why", ["drop_missing", "drop_locked", "drop_protected"])
def test_a_swap_the_user_approved_never_becomes_an_add_alone(h, dime, protect, why, approved):
    """They approved this player for that one. Another pickup of Dime's still takes the open seat."""
    arrange_day_of(h)
    jokic = player(JOKIC, "Nikola Jokic", UT, game=True)
    if why == "drop_missing":
        h.boards[None] = state([jokic], period=3, current=3, nba_date="2026-10-22")
    elif why == "drop_locked":
        edwards = player(EDWARDS, "Anthony Edwards", PG, team="MIN", locked=True)
        h.boards[None] = state([jokic, edwards], period=3, current=3, nba_date="2026-10-22")
    else:
        protect({21: [EDWARDS]})
    if approved:
        dime.pilot.ai_rows, dime.committed_under, dime.approved_at = [], "ask", NOW - timedelta(hours=6)
    r = execute(h, row(made_by_autopilot=True))
    assert r.reason == why
    if approved:
        assert r.outcome == "skipped" and h.txn_calls == []
    else:
        assert r.outcome == "executed" and h.txn_calls[0]["drop_player_id"] is None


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
    from services.dime import acting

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
    from cv_core.errors import NotFoundError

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


# ---- a lane's pickup -------------------------------------------------------------------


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


KAWHI_FOR_JOKIC = (Move(KAWHI, BE, UT, "start", "vs LAL · 7:30 PM"), Move(JOKIC, UT, BE, "bench", "no game today"))


def arrange_full(h, monkeypatch, *, day_of=False, embiid=None):
    """Day D's lineup is full once the lane's pickup is made: Jokic at UT has no game on D, Embiid at PG
    has one, and Kawhi, who plays too, comes in on the bench."""
    async def noted(*args):
        return PickupLane(lane_id=7, notify="desk", why="as_projected")
    monkeypatch.setattr(StreamLaneService, "note_pickup_settled", staticmethod(noted))
    (arrange_day_of if day_of else arrange_day_before)(h)
    embiid = embiid or player(EMBIID, "Joel Embiid", PG, team="PHI", game=True)
    board = dict(period=3, current=3 if day_of else 2, nba_date="2026-10-22")
    jokic, kawhi = player(JOKIC, "Nikola Jokic", UT), player(KAWHI, "Kawhi Leonard", BE, team="LAC", game=True)
    key = None if day_of else 3
    h.after_txn[key] = state([jokic, embiid, kawhi], version="d3b", **board)
    h.after_lineup = {key: state([jokic.model_copy(update={"lineup_slot_id": BE}), embiid,
                                  kawhi.model_copy(update={"lineup_slot_id": UT})], version="d3c", **board)}
    h.starts = KAWHI_FOR_JOKIC


@pytest.mark.unit
def test_a_lanes_pickup_takes_an_idle_starters_slot_right_away(h, monkeypatch):
    arrange_full(h, monkeypatch)
    r = execute(h, row(lane_id=7))

    assert (r.outcome, r.seated_slot, r.detail) == ("executed", "UT", None)
    sent = h.lineup_calls[0]
    assert (sent["scoring_period_id"], sent["current_scoring_period_id"]) == (3, 2)
    assert [(a["player_id"], a["to_slot_id"]) for a in h.audits[1]["moves"]] == [(KAWHI, UT), (JOKIC, BE)]
    assert len(h.lineup_calls) == 1 and h.settled[0][1]["lineup_audit_id"] == 2
    # Only what starts him is asked for, on day D, and the night before no verdict is
    assert h.planned[0][1] == {"day": DAY_D, "verdicts": None, "reaction": KAWHI, "reaction_on": "verdicts",
                               "context": {"team_id": 21, "caller": "lane_pickup"}}


def tags_and_locks(board):
    return {p.player_id: (p.injury_status, p.locked) for p in board.players}


@pytest.mark.unit
def test_the_night_before_tonights_tags_and_locks_say_nothing_of_the_day(h, monkeypatch):
    """Embiid (starting) and Wemby (whom auto-lineup sat for tonight) are out and locked tonight, and both
    may play tomorrow: neither loses a slot to the pickup for it. Jokic doesn't play tomorrow either way."""
    tonight = dict(injury_status="OUT", injured=True)
    embiid = player(EMBIID, "Joel Embiid", PG, team="PHI", game=True, locked=True).model_copy(update=tonight)
    arrange_full(h, monkeypatch, embiid=embiid)
    board = h.after_txn[3]
    board.players[0] = board.players[0].model_copy(update=tonight)
    board.players.append(player(WEMBY, "Victor Wembanyama", BE, team="SAS", game=True, locked=True).model_copy(update=tonight))
    execute(h, row(lane_id=7))
    asked_of, asked = h.planned[0]
    assert tags_and_locks(asked_of) == {JOKIC: ("OUT", False), EMBIID: (None, False), KAWHI: (None, False), WEMBY: (None, False)}
    assert asked["verdicts"] is None


@pytest.mark.unit
@pytest.mark.parametrize("now, tag, verdicts", [
    (ROLLOVER + timedelta(minutes=2), None, None),                                    # 3 AM: still last night's tag
    (DEADLINE - timedelta(minutes=91), None, None),
    (DEADLINE - timedelta(minutes=90), "OUT", {202681: ("out", None)}),               # auto-lineup's time: the day's own
])
def test_on_the_day_tags_and_verdicts_count_from_auto_lineups_time_on(h, monkeypatch, now, tag, verdicts):
    embiid = player(EMBIID, "Joel Embiid", PG, team="PHI", game=True).model_copy(update={"injury_status": "OUT"})
    arrange_full(h, monkeypatch, day_of=True, embiid=embiid)
    assert execute(h, row(lane_id=7), now=now).seated_slot == "UT"
    board, asked = h.planned[0]
    assert tags_and_locks(board)[EMBIID] == (tag, False) and asked["verdicts"] == verdicts


@pytest.mark.unit
def test_a_pickup_locked_tonight_still_takes_an_open_slot_of_the_day(h):
    arrange_day_before(h)
    board = h.after_txn[3]
    board.players[1] = board.players[1].model_copy(update={"locked": True, "lineup_locked": True})
    assert (r := execute(h)).seated_slot == "PG" and r.detail is None


@pytest.mark.unit
def test_a_lanes_pickup_the_days_fill_would_not_start_stays_on_the_bench(h, monkeypatch):
    arrange_full(h, monkeypatch)
    h.starts = ()
    r = execute(h, row(lane_id=7))
    assert (r.outcome, r.seated_slot, r.detail) == ("executed", None, "seat:no_open_slot")
    assert h.lineup_calls == []


@pytest.mark.unit
def test_nobody_is_benched_for_a_pickup_unless_a_lane_or_its_owner_says_so(h, monkeypatch):
    arrange_full(h, monkeypatch)
    assert execute(h, row()).detail == "seat:no_open_slot"          # the user's own, with the box unticked
    arrange_full(h, monkeypatch)
    h.auto_lineup = False
    assert execute(h, row(lane_id=7)).detail == "seat:no_open_slot"
    assert h.planned == [] and h.lineup_calls == []


@pytest.mark.unit
def test_dimes_own_pickup_sits_somebody_only_where_auto_lineup_starts_him_again(h, dime, monkeypatch):
    """The owner saw no box: Dime scheduled it in a check-in, on a team that may have given it no lineup."""
    arrange_full(h, monkeypatch)
    h.auto_lineup = False
    assert execute(h, row(start_over_idle=True, made_by_autopilot=True)).detail == "seat:no_open_slot"
    assert h.planned == [] and h.lineup_calls == []
    arrange_full(h, monkeypatch)
    h.auto_lineup = True
    assert execute(h, row(start_over_idle=True, made_by_autopilot=True)).seated_slot == "UT"


@pytest.mark.unit
@pytest.mark.parametrize("auto_lineup", [True, False])
def test_a_scheduled_pickup_its_owner_ticked_starts_over_an_idle_starter(h, monkeypatch, auto_lineup):
    """The box on the desk's tray says that the one who sits stays benched without auto-lineup, so it isn't
    asked for here."""
    arrange_full(h, monkeypatch)
    h.auto_lineup = auto_lineup
    r = execute(h, row(start_over_idle=True))

    assert (r.outcome, r.seated_slot, r.detail) == ("executed", "UT", None)
    assert [(a["player_id"], a["to_slot_id"]) for a in h.audits[1]["moves"]] == [(KAWHI, UT), (JOKIC, BE)]
    assert h.planned[0][1]["context"] == {"team_id": 21, "caller": "pickup"}


@pytest.mark.unit
def test_on_the_day_without_auto_lineup_no_starter_with_a_game_may_sit(h, monkeypatch):
    """The box named a starter with no game, and nobody would put Embiid back if he is cleared. Wemby stays out
    of the way on the bench: he is out, so the pickup goes before him."""
    out = {"injury_status": "OUT"}
    embiid = player(EMBIID, "Joel Embiid", PG, team="PHI", game=True).model_copy(update={**out, "nba_player_id": 202681})
    arrange_full(h, monkeypatch, day_of=True, embiid=embiid)
    h.after_txn[None].players.append(player(WEMBY, "Victor Wembanyama", BE, team="SAS", game=True).model_copy(update=out))
    h.auto_lineup = False
    assert execute(h, row(start_over_idle=True), now=DEADLINE - timedelta(minutes=30)).seated_slot == "UT"
    board, asked = h.planned[0]
    tags = tags_and_locks(board)
    assert tags[EMBIID] == (None, False) and tags[WEMBY] == ("OUT", False)
    assert asked["verdicts"] is None                                # ours said that Embiid is out


@pytest.mark.unit
def test_a_day_that_turned_between_the_add_and_the_seat_is_left_alone(h, monkeypatch):
    """ESPN answers a read without a day with its own day: past 3 AM ET that is the next one's lineup."""
    arrange_full(h, monkeypatch, day_of=True)
    h.after_txn[None] = h.after_txn[None].model_copy(update={"scoring_period_id": 4, "current_scoring_period_id": 4})
    r = execute(h, row(start_over_idle=True))
    assert (r.outcome, r.seated_slot, r.detail) == ("executed", None, "seat:day_passed")
    assert h.planned == [] and h.lineup_calls == []


@pytest.mark.unit
def test_a_plan_the_features_service_cant_make_leaves_the_pickup_made(h, monkeypatch):
    arrange_full(h, monkeypatch)
    h.starts = fantasy_client.unavailable()
    r = execute(h, row(lane_id=7))
    assert (r.outcome, r.seated_slot) == ("executed", None) and r.detail.startswith("seat:")
    assert h.lineup_calls == [] and h.settled[0][1]["status"] == "executed"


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


# ---- a claimed row's attempt ---------------------------------------------------------------


@pytest.mark.unit
def test_attempt_claimed_reports_a_spent_row_and_defers_a_crash(h, monkeypatch):
    spent = row(status="failed", reason="max_attempts", detail="espn_busy", attempts=6)   # settled by the claim
    result = run(svc.ScheduledPickupService.attempt_claimed(spent, NOW))
    assert (result.outcome, result.reason, result.detail) == ("failed", "max_attempts", "espn_busy")
    assert h.reads == [] and h.txn_calls == [] and h.settled == [] and h.deferred == []

    async def boom(row, now):
        raise RuntimeError("the board read blew up")
    monkeypatch.setattr(svc.ScheduledPickupService, "_execute_one", staticmethod(boom))
    result = run(svc.ScheduledPickupService.attempt_claimed(row(), NOW))
    assert result.outcome == "deferred"
    assert [(d[0], d[2]) for d in h.deferred] == [(1, "error")] and "blew up" in h.deferred[0][3]


@pytest.mark.unit
def test_a_row_that_stopped_being_the_attempts_is_not_reported(h):
    arrange_day_before(h)
    h.pool = {}                                  # the attempt would settle it skipped ...
    h.held = False                               # ... but a cancel or a later claim got there first
    assert run(svc.ScheduledPickupService.attempt_claimed(row(), NOW)) is None


# ---- schedule -----------------------------------------------------------------------------


@pytest.fixture
def scheduling(h, monkeypatch):
    """The Pickup flow's commands are faked: `flow_writes` is what it was asked to store."""
    h.windows = []
    h.flow_writes = []
    h.boards_before_waiting = []
    h.waiting = {}                               # the team's other pickups still to be made: player -> day

    def waiting_days(team_id, besides=None):
        h.boards_before_waiting.append(len(h.reads))
        return [day for player_id, day in h.waiting.items() if player_id != besides]

    def window_for(nba_date):
        h.windows.append(nba_date)
        return svc.AttemptWindow(not_before_at=NOW, deadline_at=DEADLINE, rule="first_tip_prev")

    async def flow_schedule(req, before_send=None):
        if before_send is not None:
            await before_send(7)
        h.flow_writes.append(req)
        return svc.to_schema(row(id=7, attempts=0, next_attempt_at=None, scoring_period_id=req.scoring_period_id,
                                 not_before_at=req.not_before_at, add_player_id=req.add_player_id,
                                 add_name=req.add_name, drop_player_id=req.drop_player_id, drop_name=req.drop_name))

    monkeypatch.setattr(svc, "_window_for", window_for)
    monkeypatch.setattr(svc.waiting_pickups, "days", waiting_days)
    monkeypatch.setattr(pickup_flow, "schedule", flow_schedule)
    # The lineup reader maps an ESPN day through the season calendar; pin it to 2026-27 here.
    from cv_core import schedule_service
    monkeypatch.setattr(schedule_service, "date_for_espn_scoring_period",
                        lambda period, season=None: date(2026, 10, 20) + timedelta(days=int(period) - 1))
    h.boards = {None: state([player(JOKIC, "Nikola Jokic", UT, game=True, started=True),
                             player(EDWARDS, "Anthony Edwards", BE, team="MIN", locked=True)])}
    h.pool = {KAWHI: pool(locked=True)}
    return h


def schedule(req, **kw):
    return run(svc.ScheduledPickupService.schedule(TEAM, LEAGUE, req, **kw))


@pytest.mark.unit
def test_schedule_stores_the_row_ignoring_todays_locks(scheduling):
    h = scheduling
    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))

    (req,) = h.flow_writes
    assert (req.team_id, req.user_id, req.add_player_id, req.drop_player_id) == (21, 11, KAWHI, EDWARDS)
    assert (req.add_name, req.add_team, req.drop_name, req.drop_team) == ("Kawhi Leonard", "LAC", "Anthony Edwards", "MIN")
    assert (req.scoring_period_id, req.nba_date, req.not_before_at, req.deadline_at) == (3, DAY_D, NOW, DEADLINE)
    assert req.made_by_autopilot is False
    assert h.windows == [DAY_D]
    assert resp.data.id == 7 and resp.data.status == "pending" and resp.data.add.name == "Kawhi Leonard"
    assert resp.data.drop.player_id == EDWARDS and "scheduled for ESPN day 3" in resp.message


@pytest.mark.unit
def test_schedule_refuses_to_drop_a_stream_lanes_holder(scheduling):
    scheduling.lane_holders = {EDWARDS}
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert exc.value.data["reason"] == "drop_is_lane_holder" and scheduling.flow_writes == []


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
    assert h.flow_writes == []
    # A day in the next matchup may still count there.
    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=8))
    assert resp.data.status == "pending"


@pytest.mark.unit
def test_schedule_counts_the_pickups_already_waiting_toward_the_leagues_limit(scheduling):
    h = scheduling
    h.boards = {None: h.boards[None].model_copy(update={"acquisitions": limits(matchup_used=3)})}
    ask = SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3)
    h.waiting = {99: DAY_D}                      # it takes the last add, so this one would be skipped when it came due
    with pytest.raises(svc.ScheduledPickupInvalid) as exc:
        schedule(ask)
    assert exc.value.data["reason"] == "acquisition_limit"
    assert exc.value.message == "Every add this matchup allows is used (3 of 4), with 1 more scheduled"
    assert h.boards_before_waiting == [0]        # read first: one made between the two reads is counted twice, never missed
    assert h.flow_writes == []
    # One for the next matchup takes nothing from this one, and his own is told as scheduled twice (the flow's answer)
    for waiting in ({99: date(2026, 10, 27)}, {KAWHI: DAY_D}):
        h.waiting = waiting
        assert schedule(ask).data.status == "pending"


@pytest.mark.unit
def test_schedule_refuses_today_and_the_past(scheduling):
    for day in (2, 1):
        with pytest.raises(svc.ScheduledPickupInvalid) as exc:
            schedule(SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=day))
        assert exc.value.data["reason"] == "not_future"
    assert scheduling.flow_writes == []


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
    from cv_core.errors import AppError
    from services.dime import proposals
    h = scheduling
    seen = SimpleNamespace(for_send=[], sent=[], named=[], refuse=None)

    async def for_send(proposal_id, user_id, team_id, *, kind, add, drop, scoring_period_id=None, now=None):
        seen.for_send.append((proposal_id, user_id, team_id, kind, add, drop, scoring_period_id, len(h.flow_writes)))
        if seen.refuse:
            raise seen.refuse
        return SimpleNamespace(kind=kind, action={"start_over_idle": True, "over": None})

    async def mark_sent(proposal_id, *, audit_id=None, pickup_id=None, now=None):
        seen.sent.append((proposal_id, audit_id, pickup_id))

    async def name(pickup_id):
        seen.named.append((pickup_id, len(h.flow_writes)))
    monkeypatch.setattr(proposals, "for_send", for_send)
    monkeypatch.setattr(proposals, "mark_sent", mark_sent)

    resp = schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3, proposal_id=31))

    assert resp.data.id == 7
    assert seen.for_send == [(31, 11, 21, "scheduled", KAWHI, EDWARDS, 3, 0)]     # checked before the row was stored
    assert seen.sent == [(31, None, 7)]

    seen.refuse = AppError("AI_PROPOSAL_MISMATCH", "The move being sent is not the one this chip proposes", status_code=422)
    with pytest.raises(AppError):
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3, proposal_id=31))
    assert len(h.flow_writes) == 1 and len(seen.sent) == 1

    schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3))
    assert len(seen.for_send) == 2 and len(seen.sent) == 1 and len(h.flow_writes) == 2

    # One Dime sends itself is named on its chip before the command goes out
    seen.refuse = None
    schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3, proposal_id=32),
             by_autopilot=True, before_send=name)
    assert seen.named == [(7, 2)] and len(h.flow_writes) == 3
    # He starts over somebody only when the request says so: a page that didn't name who sits says nothing, and
    # the chip doesn't answer for it
    assert [w.start_over_idle for w in h.flow_writes] == [False, False, False]
    for chip in (33, None):
        schedule(SchedulePickupReq(add_player_id=KAWHI, drop_player_id=EDWARDS, scoring_period_id=3, proposal_id=chip,
                                   start_over_idle=True))
    assert [w.start_over_idle for w in h.flow_writes][3:] == [True, True]


@pytest.mark.unit
def test_schedule_surfaces_a_duplicate_as_409(scheduling, monkeypatch):
    async def dup(req, before_send=None):
        raise svc.ScheduledPickupDuplicate()
    monkeypatch.setattr(pickup_flow, "schedule", dup)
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
    with pytest.raises(move_door.RosterWriteBlocked):
        run(svc.ScheduledPickupService.schedule(TEAM, yahoo, SchedulePickupReq(add_player_id=KAWHI, scoring_period_id=3)))
    h.boards[None] = state([], can_write=False, reason="not_team_owner")
    with pytest.raises(move_door.RosterWriteBlocked) as exc:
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


@pytest.fixture
def cancelling(monkeypatch):
    """The Pickup flow's cancel, answering `outcome` (and the row it found)."""
    c = SimpleNamespace(outcome="cancelled", asked=[])

    async def flow_cancel(team_id, pickup_id):
        c.asked.append((team_id, pickup_id))
        if c.outcome == "not_found":
            return c.outcome, None
        found = {"cancelled": dict(status="cancelled"), "not_pending": dict(status="executed"),
                 "in_progress": dict(status="pending", reason="in_progress")}[c.outcome]
        return c.outcome, svc.to_schema(row(id=pickup_id, **found))
    monkeypatch.setattr(pickup_flow, "cancel", flow_cancel)
    return c


@pytest.mark.unit
def test_cancel_outcomes(h, cancelling):
    from cv_core.errors import NotFoundError
    resp = run(svc.ScheduledPickupService.cancel(TEAM, 5))
    assert cancelling.asked == [(21, 5)] and resp.data.status == "cancelled" and "cancelled" in resp.message

    cancelling.outcome = "not_pending"
    with pytest.raises(svc.ScheduledPickupNotPending) as exc:
        run(svc.ScheduledPickupService.cancel(TEAM, 5))
    assert exc.value.data["status"] == "executed"

    cancelling.outcome = "in_progress"
    with pytest.raises(svc.ScheduledPickupInProgress) as exc:
        run(svc.ScheduledPickupService.cancel(TEAM, 5))
    assert exc.value.status_code == 409 and exc.value.data["status"] == "pending"
    assert exc.value.data["pickup"]["reason"] == "in_progress"

    cancelling.outcome = "not_found"
    with pytest.raises(NotFoundError):
        run(svc.ScheduledPickupService.cancel(TEAM, 5))


@pytest.mark.unit
def test_dimes_cancel_chip_is_checked_as_this_pickup_first_and_marked_sent_once_cancelled(h, monkeypatch, cancelling):
    from cv_core.errors import ConflictError
    from services.dime import proposals, steering as ai_steering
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
    run(svc.ScheduledPickupService.cancel(TEAM, 1, 41))
    assert asked == [(41, 11, 21, "cancel_pickup", {"pickup_id": 1})] and sent == [(41, {"pickup_id": 1})]

    # Refused, nothing is cancelled; already made, the chip stays as it was
    cancelling.asked.clear()
    refuse.append(ConflictError("AI_PROPOSAL_NOT_PENDING", "Already sent"))
    with pytest.raises(ConflictError):
        run(svc.ScheduledPickupService.cancel(TEAM, 1, 41))
    assert cancelling.asked == []
    refuse.clear()
    cancelling.outcome = "not_pending"
    with pytest.raises(svc.ScheduledPickupNotPending):
        run(svc.ScheduledPickupService.cancel(TEAM, 1, 41))
    assert len(sent) == 1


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
    from services.moves import roster_protection

    async def down(team_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(roster_protection, "ids", down)
    arrange_day_before(h)
    assert execute(h).outcome == "deferred"
    assert [d[2] for d in h.deferred] == ["protections_unread"] and h.txn_calls == []


@pytest.mark.unit
def test_a_drop_protected_under_the_attempt_is_refused_before_espn_and_never_marked_sent(h, monkeypatch):
    """Protected between this attempt's own check and the write: the door's check refuses it
    before the in-flight mark, so the row settles skipped instead of waiting on a write that never left."""
    from services.moves import roster_protection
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
    """Protected after the door's first check, while the in-flight mark was being taken
    (protecting finds the pickup held, so it can't cancel it): the check after the mark refuses
    it, nothing reaches ESPN, and settling skipped clears the mark."""
    from services.moves import roster_protection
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
    assert exc.value.data["reason"] == "drop_protected" and scheduling.flow_writes == []
    assert exc.value.message == "Anthony Edwards is protected: unprotect him in the Week desk to drop him"


@pytest.mark.unit
def test_a_result_carries_its_lane_even_when_the_lanes_details_could_not_be_read():
    row = SimpleNamespace(id=1, team_id=7, user_id=42, add_player_id=5104157, add_name="Victor Wembanyama",
                          add_team="SAS", drop_player_id=None, drop_name=None, drop_team=None,
                          nba_date=date(2026, 12, 19), scoring_period_id=60, lane_id=3)
    result = svc.ScheduledPickupService._result(row, "executed", None, lane=None)
    assert result.lane_id == 3 and result.lane is None
    row.lane_id = None
    assert svc.ScheduledPickupService._result(row, "executed", None).lane_id is None
