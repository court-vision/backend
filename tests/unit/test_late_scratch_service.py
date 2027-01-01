"""
services.moves.late_scratch_service without ESPN, the writer, the features service or Postgres:
the board read is a queue of prebuilt LineupStates, the writer a queue of results, the
reaction's plan (services/moves/day_plan.py, planned on the features service) is set by each
test, and the team list, verdicts, today's swaps and the audit row are in-memory fakes.
Which chain answers a change is the planner's (its tests are the features service's); here
is what it is asked, and what each answer becomes.

A small league (PG, UT, two bench): a guard starts at PG, the UT is the player whose
verdict changes, one bench guard has a game and one doesn't.
"""

import asyncio
from collections import defaultdict
from datetime import date
from types import SimpleNamespace

import pytest

from schemas.common import FantasyProvider, LeagueInfo
from schemas.lineup_editor import LineupPlayer, LineupReactReq, LineupState
from services.clients import fantasy_writer_client
from services.moves import late_scratch_service as late, lineup_editor_service as svc
from services.moves import move_door
from services.numbers import optimizer_client
from services.moves.day_plan import DayPlan
from services.steps.late_scratch_flow import retries
from services.clients.fantasy_writer_client import FantasyWriterRejected, WriterResult
from services.leagues.lineup_planner import Move, Plan

PG, UT, BE = 0, 11, 12
COUNTS = {"0": 1, "11": 1, "12": 2}
LEAGUE = LeagueInfo(provider=FantasyProvider.ESPN, league_id=552315826, team_name="Test", year=2027,
                    espn_s2="s2", swid="{SWID}", espn_team_id=3)
DAY = date(2026, 11, 10)
UT_STARTER, BENCH_GUARD, IDLE = 102, 103, 104   # NBA ids; ESPN ids are these minus 100


def player(nba_id, slot, *, game=True, status=None, locked=False, value=10.0):
    return LineupPlayer(
        player_id=nba_id - 100, nba_player_id=nba_id, name=f"P{nba_id}", team="NYK", lineup_slot_id=slot,
        lineup_slot=str(slot), eligible_slot_ids=[PG, UT, BE], eligible_slots=["PG", "UT", "BE"],
        injured=status == "OUT", injury_status=status, lineup_locked=locked, has_game_today=game,
        opponent="vs BOS" if game else None, game_time_et="19:30" if game else None, locked=locked,
        playable=game and status != "OUT", avg_points=value,
    )


def board(*, ut=None, bench=None, nba_date="2026-11-10", can_write=True, version="v1"):
    players = [player(101, PG), ut or player(UT_STARTER, UT), bench or player(BENCH_GUARD, BE),
               player(IDLE, BE, game=False)]
    return LineupState(
        provider=FantasyProvider.ESPN, team_name="Test", espn_team_id=3, nba_date=nba_date, scoring_period_id=24,
        scoring_period_source="provider", first_game_time_et="19:30", slot_counts=COUNTS, players=players,
        can_write=can_write, roster_version=version, fetched_at="now",
    )


def swapped():
    return board(ut=player(BENCH_GUARD, UT), bench=player(UT_STARTER, BE), version="v2")


# The planner's chain for the UT starter's change: the bench guard (ESPN 3) takes the UT, he (ESPN 2) sits.
SWAP = Plan(moves=(Move(3, BE, UT, "start", "vs BOS · 7:30 PM"), Move(2, UT, BE, "bench", "OUT")), unfilled=(),
            summary="P103 starts at UT for P102")
NOOP = Plan(moves=(), unfilled=(), summary="")


def change(verdict="out", pid=UT_STARTER, previous="questionable"):
    return LineupReactReq(player_id=pid, game_date=DAY, verdict=verdict, previous_verdict=previous,
                          reason="Left Ankle; Sprain", source="espn_injuries")


@pytest.fixture
def h(monkeypatch):
    h = SimpleNamespace(teams=[(22, 7, "act")], reads=[], writer=[], writer_calls=[], audits=[], updates=[],
                        verdicts={}, swaps=(0, set()), plan=SWAP, asked=[])

    async def fake_plan(state, league_info, **kwargs):
        h.asked.append(kwargs)
        if isinstance(h.plan, Exception):
            raise h.plan
        return DayPlan(reaction=h.plan)

    async def fake_read(team_id, league_info, **kwargs):
        nxt = h.reads.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def fake_apply(payload):
        h.writer_calls.append(payload)
        nxt = h.writer.pop(0) if h.writer else WriterResult(True, 200, 200, "{}")
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def direct_run_db(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def audit_insert(user_id, team_id, nba_date, period, source, moves, key, *, kind, trigger_player_id):
        h.audits.append({"team_id": team_id, "source": source, "moves": moves, "trigger_player_id": trigger_player_id})
        return len(h.audits)

    monkeypatch.setattr(svc.LineupReadService, "read", staticmethod(fake_read))
    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", fake_apply)
    monkeypatch.setattr(move_door, "run_db", direct_run_db)
    monkeypatch.setattr(late, "run_db", direct_run_db)
    monkeypatch.setattr(move_door, "_note", audit_insert)
    monkeypatch.setattr(move_door, "_took", lambda audit_id, provider_status: None)
    monkeypatch.setattr(move_door, "_settle", lambda audit_id, status, **kw: h.updates.append((audit_id, status)))
    monkeypatch.setattr(late, "_load_team_for_job", lambda team_id, user_id: (LEAGUE, {}))
    monkeypatch.setattr(late, "_teams", lambda: list(h.teams))
    monkeypatch.setattr(late.day_plan, "plan", fake_plan)
    monkeypatch.setattr(late, "_verdicts", lambda ids, day: dict(h.verdicts))
    monkeypatch.setattr(late, "_swaps_today", lambda team_id, day: h.swaps)
    monkeypatch.setattr(late.settings, "roster_writes_enabled", True)
    monkeypatch.setattr(late.settings, "late_scratch_swaps_per_day", 3)
    # Each test runs its own event loop; a lock waited on in one can't be waited on in the next.
    monkeypatch.setattr(late, "_team_locks", defaultdict(asyncio.Lock))
    return h


def react(req):
    return asyncio.run(late.LateScratchService.react(req)).data


def moves(team):
    return [(m.player_id, m.from_slot_id, m.to_slot_id, m.role) for m in team.moves]


@pytest.mark.unit
def test_a_starter_ruled_out_sits_for_the_healthy_bench_guard(h):
    h.reads = [board(), swapped()]
    team = react(change()).teams[0]

    assert (team.team_id, team.user_id, team.level, team.outcome, team.verified) == (22, 7, "act", "applied", True)
    assert team.player_name == "P102"
    assert moves(team) == [(3, BE, UT, "start"), (2, UT, BE, "bench")]
    assert team.moves[1].note == "OUT"
    assert h.audits == [{"team_id": 22, "source": "availability", "trigger_player_id": UT_STARTER,
                         "moves": [{"player_id": 3, "from_slot_id": BE, "to_slot_id": UT, "role": "start",
                                    "note": "vs BOS · 7:30 PM"},
                                   {"player_id": 2, "from_slot_id": UT, "to_slot_id": BE, "role": "bench",
                                    "note": "OUT"}]}]
    assert h.updates == [(1, "applied")]
    # Only the chain that answers him, on our verdicts for the day
    assert h.asked == [{"day": DAY, "verdicts": {UT_STARTER: ("out", "questionable")}, "reaction": 2,
                        "reaction_on": "verdicts", "context": {"team_id": 22, "caller": "late_scratch"}}]


@pytest.mark.unit
def test_the_plan_hears_our_verdicts_with_the_change_answered_as_the_newest(h):
    """ESPN still lists the bench guard healthy, but our verdict has him out; the stored verdict for
    the player whose change this is may lag the change itself."""
    h.reads = [board()]
    h.plan = NOOP
    h.verdicts = {BENCH_GUARD: ("out", "available"), UT_STARTER: ("questionable", "questionable")}
    react(change("doubtful", previous="out"))
    assert h.asked[0]["verdicts"] == {BENCH_GUARD: ("out", "available"), UT_STARTER: ("doubtful", "out")}


@pytest.mark.unit
def test_a_plan_that_moves_nobody_is_a_noop_with_why(h):
    h.plan = NOOP
    h.reads = [board()]
    team = react(change()).teams[0]
    assert (team.outcome, team.reason) == ("noop", "no_better_bench_player")

    h.reads = [board()]
    team = react(change("available", pid=BENCH_GUARD, previous="out")).teams[0]
    assert (team.outcome, team.reason) == ("noop", "no_slot")
    assert h.writer_calls == [] and h.audits == []


@pytest.mark.unit
def test_a_bench_player_now_available_starts_over_one_ruled_out(h):
    h.reads = [board(ut=player(UT_STARTER, UT, status="OUT"), bench=player(BENCH_GUARD, BE, status="OUT")),
               swapped()]
    h.verdicts = {UT_STARTER: ("out", "questionable")}
    team = react(change("available", pid=BENCH_GUARD, previous="out")).teams[0]

    assert team.outcome == "applied"
    assert moves(team) == [(3, BE, UT, "start"), (2, UT, BE, "bench")]
    assert h.audits[0]["trigger_player_id"] == BENCH_GUARD
    assert h.asked[0]["reaction"] == 3
    assert h.asked[0]["verdicts"] == {UT_STARTER: ("out", "questionable"), BENCH_GUARD: ("available", "out")}


@pytest.mark.unit
def test_without_the_planner_the_team_fails_this_pass_and_is_answered_again(h, monkeypatch):
    """Nothing plans the swap in Python: the team's pass fails before any write, and the event job
    sends the change again while the game day lasts."""
    h.teams = [(22, 7, "act"), (23, 8, "act")]
    h.reads = [board(), board(), swapped()]
    plans = [optimizer_client.unavailable(), SWAP]

    async def one_then_the_other(state, league_info, **kwargs):
        h.asked.append(kwargs)
        nxt = plans.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return DayPlan(reaction=nxt)

    monkeypatch.setattr(late.day_plan, "plan", one_then_the_other)
    first, second = react(change()).teams
    assert (first.team_id, first.outcome, first.reason) == (22, "failed", "unexpected_error") and retries(first)
    assert (second.team_id, second.outcome) == (23, "applied")
    assert len(h.writer_calls) == 1


@pytest.mark.unit
@pytest.mark.parametrize("read,req,reason", [
    (board(nba_date="2026-11-11"), change(), "not_today"),
    (board(), change(pid=999), "not_rostered"),
    (board(ut=player(UT_STARTER, UT, locked=True)), change(), "locked"),
    (board(ut=player(UT_STARTER, UT, game=False)), change(), "no_game"),
    (board(), change("available"), "not_on_bench"),
    (board(), change(pid=BENCH_GUARD), "not_starting"),
])
def test_skips_with_a_reason(h, read, req, reason):
    h.reads = [read]
    team = react(req).teams[0]
    assert (team.outcome, team.reason) == ("skipped", reason)
    assert h.writer_calls == [] and h.audits == []


@pytest.mark.unit
def test_with_writes_off_or_an_unwritable_board_it_is_a_plan(h, monkeypatch):
    monkeypatch.setattr(late.settings, "roster_writes_enabled", False)
    h.reads = [board()]
    team = react(change()).teams[0]
    assert (team.outcome, team.reason) == ("planned", "writes_disabled")
    assert moves(team) == [(3, BE, UT, "start"), (2, UT, BE, "bench")]

    monkeypatch.setattr(late.settings, "roster_writes_enabled", True)
    h.reads = [board(can_write=False)]
    assert react(change()).teams[0].outcome == "planned"
    assert h.writer_calls == []


@pytest.mark.unit
def test_once_per_player_and_at_most_the_daily_cap(h):
    h.reads = [board()]
    h.swaps = (1, {UT_STARTER})
    assert react(change()).teams[0].reason == "already_swapped"

    h.reads = [board()]
    h.swaps = (3, {1, 2, 3})
    assert react(change()).teams[0].reason == "daily_cap"
    assert h.writer_calls == []


@pytest.mark.unit
def test_a_rejected_write_or_a_failed_read_is_reported_not_raised(h):
    h.teams = [(22, 7, "act"), (23, 7, "act")]
    h.reads = [board(), RuntimeError("espn down")]
    h.writer = [FantasyWriterRejected("ESPN says the roster is locked", espn_status=409)]
    first, second = react(change()).teams

    assert (first.outcome, first.reason) == ("rejected", "ESPN says the roster is locked")
    assert (second.team_id, second.outcome, second.reason) == (23, "failed", "read_failed")


@pytest.mark.unit
def test_no_team_at_notify_or_act_is_no_team_asked(h):
    h.teams = []
    data = react(change())
    assert data.teams == [] and (data.player_id, data.verdict) == (UT_STARTER, "out")


@pytest.mark.unit
def test_at_notify_the_swap_is_a_plan_for_the_email(h):
    h.teams = [(22, 7, "notify")]
    h.reads = [board()]
    team = react(change()).teams[0]
    assert (team.level, team.outcome, team.reason) == ("notify", "planned", "notify")
    assert moves(team) == [(3, BE, UT, "start"), (2, UT, BE, "bench")]
    assert h.writer_calls == [] and h.audits == []


@pytest.mark.unit
def test_an_error_in_one_teams_pass_is_that_teams_failure(h, monkeypatch):
    h.teams = [(22, 7, "act"), (23, 8, "act")]
    h.reads = [board(), board(), swapped()]
    calls = []

    def verdicts(ids, day):
        calls.append(day)
        if len(calls) == 1:
            raise RuntimeError("database capacity")
        return {}

    monkeypatch.setattr(late, "_verdicts", verdicts)
    first, second = react(change()).teams

    assert (first.team_id, first.user_id, first.outcome, first.reason) == (22, 7, "failed", "unexpected_error")
    assert (second.team_id, second.outcome) == (23, "applied")


@pytest.mark.unit
def test_a_write_that_raises_after_it_was_sent_is_uncertain(h, monkeypatch):
    h.reads = [board(), swapped()]

    def audit_update(audit_id, status, **kw):
        raise RuntimeError("duplicate key value violates unique constraint")

    monkeypatch.setattr(move_door, "_settle", audit_update)
    team = react(change()).teams[0]

    assert (team.outcome, team.reason) == ("failed", "write_uncertain")
    assert moves(team) == [(3, BE, UT, "start"), (2, UT, BE, "bench")]
    assert len(h.writer_calls) == 1


@pytest.mark.unit
def test_two_changes_answered_at_once_keep_the_daily_cap(h, monkeypatch):
    monkeypatch.setattr(late.settings, "late_scratch_swaps_per_day", 1)
    monkeypatch.setattr(late, "_swaps_today",
                        lambda team_id, day: (sum(1 for _, status in h.updates if status == "applied"), set()))
    # The first change's board and its verify read, then the second's: he is starting again by then.
    h.reads = [board(), swapped(), board()]

    async def slow_apply(payload):
        h.writer_calls.append(payload)
        await asyncio.sleep(0)  # the second change is answered while the first is at ESPN
        return WriterResult(True, 200, 200, "{}")

    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", slow_apply)

    async def both():
        return await asyncio.gather(late.LateScratchService.react(change()), late.LateScratchService.react(change()))

    first, second = (r.data.teams[0] for r in asyncio.run(both()))
    assert first.outcome == "applied"
    assert (second.outcome, second.reason) == ("skipped", "daily_cap")
    assert len(h.writer_calls) == 1


@pytest.mark.unit
def test_a_change_that_waited_plans_from_the_board_the_first_one_left(h, monkeypatch):
    """The second change reads the board after the first one's swap: he is benched already, so
    nothing stale is written."""
    h.reads = [board(), swapped(), swapped()]

    async def slow_apply(payload):
        h.writer_calls.append(payload)
        await asyncio.sleep(0)
        return WriterResult(True, 200, 200, "{}")

    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", slow_apply)

    async def both():
        return await asyncio.gather(late.LateScratchService.react(change()), late.LateScratchService.react(change()))

    first, second = (r.data.teams[0] for r in asyncio.run(both()))
    assert first.outcome == "applied"
    assert (second.outcome, second.reason) == ("skipped", "not_starting")
    assert len(h.writer_calls) == 1


@pytest.mark.unit
def test_a_team_at_notify_takes_no_lock(h, monkeypatch, shared_redis):
    from core import shared_state

    h.teams = [(22, 7, "notify")]
    asyncio.run(shared_state.take_lock("late-scratch:team:22", hold_s=120, wait_s=0))   # another worker's act pass
    monkeypatch.setattr(late, "LOCK_WAIT_S", 0.02)
    h.reads = [board()]
    team = react(change()).teams[0]
    assert (team.outcome, team.reason) == ("planned", "notify")


class _EveryAskItsOwnLock(dict):
    """`_team_locks` as two worker processes see it: each has its own, so they exclude nothing."""

    def __getitem__(self, team_id):
        return asyncio.Lock()


@pytest.mark.unit
def test_two_workers_answering_at_once_keep_the_daily_cap(h, monkeypatch, shared_redis):
    from core import shared_state

    monkeypatch.setattr(late, "_team_locks", _EveryAskItsOwnLock())
    monkeypatch.setattr(late.settings, "late_scratch_swaps_per_day", 1)
    monkeypatch.setattr(late, "_swaps_today",
                        lambda team_id, day: (sum(1 for _, status in h.updates if status == "applied"), set()))
    monkeypatch.setattr(shared_state, "take_lock", _quick(shared_state.take_lock))
    h.reads = [board(), swapped(), board()]

    async def slow_apply(payload):
        h.writer_calls.append(payload)
        await asyncio.sleep(0.02)  # the other worker's change is answered while this one is at ESPN
        return WriterResult(True, 200, 200, "{}")

    monkeypatch.setattr(fantasy_writer_client, "apply_lineup", slow_apply)

    async def both():
        return await asyncio.gather(late.LateScratchService.react(change()), late.LateScratchService.react(change()))

    outcomes = sorted((r.data.teams[0].outcome, r.data.teams[0].reason) for r in asyncio.run(both()))
    assert outcomes == [("applied", None), ("skipped", "daily_cap")]
    assert len(h.writer_calls) == 1
    assert shared_state.key("lock", "late-scratch:team:22") not in shared_redis.values   # released


def _quick(take_lock):
    """take_lock polling every 5 ms, so a test's wait is short."""
    async def take(name, *, hold_s, wait_s, poll_s=0.1):
        return await take_lock(name, hold_s=hold_s, wait_s=wait_s, poll_s=0.005)
    return take


@pytest.mark.unit
def test_a_team_another_worker_holds_too_long_is_skipped(h, monkeypatch, shared_redis):
    from core import shared_state

    asyncio.run(shared_state.take_lock("late-scratch:team:22", hold_s=120, wait_s=0))
    monkeypatch.setattr(late, "LOCK_WAIT_S", 0.02)
    monkeypatch.setattr(shared_state, "take_lock", _quick(shared_state.take_lock))
    team = react(change()).teams[0]
    assert (team.outcome, team.reason) == ("skipped", "busy")
    assert h.writer_calls == []                 # nor was the board read (h.reads is empty)


@pytest.mark.unit
def test_with_redis_down_the_swap_still_goes_out(h, shared_redis):
    shared_redis.fail = True
    h.reads = [board(), swapped()]
    team = react(change()).teams[0]
    assert (team.outcome, team.verified) == ("applied", True)
    assert len(h.writer_calls) == 1


@pytest.mark.unit
def test_teams_an_earlier_pass_answered_are_left_alone(h):
    """A second pass over a change (services/steps/late_scratch_flow.py) answers only the teams the
    first left open: the rest are not read, swapped or reported again."""
    h.teams = [(22, 7, "act"), (23, 8, "act")]
    h.reads = [board(), swapped()]
    out = asyncio.run(late.LateScratchService.react(change(), skip=frozenset({22}))).data

    assert [(t.team_id, t.outcome) for t in out.teams] == [(23, "applied")]
