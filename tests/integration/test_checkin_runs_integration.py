"""
Integration: a check-in as the step of its flow, against the real schema (migration 0097) and Postgres's own
locks. One run at a time, whoever asks; a check-in whose process was killed is run again once, told what the
first run had decided; and a third time it ends. The turn itself is stubbed.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import pytest

from core import locks
from core.settings import settings
from cv_core.errors import AppError
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.nba_calendar import fantasy_day
from cv_core.jev import JevClient
from db.base import run_db
from db.models.ai_conversations import AiConversation, AiProposal, AiSpend, AiTurn
from db.models.autopilot import AiCheckin, AiCheckinGraph, AiDecision, Autopilot, AutopilotAction
from db.models.scheduled_pickups import ScheduledPickup
from schemas.flows import RunCheckin, SchedulePickup
from services.steps import checkin_flow, pickup_flow
from services.clients import flows_client
from services.dime import acting, agent, checkin_graph_runs, checkins, conversations, decisions, proposals, spend, tools
from services.dime.checkin_board import ROSTER_COLUMNS
from services.moves.move_door import RosterWriteUnknown, _note, _settle
from services.leagues.write_readback import MAY_BE_MADE

pytestmark = [pytest.mark.integration]

BACKEND = Path(__file__).parents[2]


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture
def me(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "autopilot_monthly_budget_usd", 100.0)
    monkeypatch.setattr(settings, "ai_agent_turn_max_usd", 1.0)
    monkeypatch.setattr(settings, "autopilot_checkin_stagger_seconds", 0.0)
    return User.create(email="dime1@courtvision.dev", clerk_user_id="user_dime_1", created_at=_now())


@pytest.fixture
def team(me):
    return Team.create(user_id=me.user_id, team_identifier="1234Mine",
                       league_info='{"provider": "espn", "league_id": 1234, "team_name": "Mine", "year": 2027}')


@pytest.fixture
def turns(monkeypatch):
    """The turns that ran, each answered after `takes` seconds."""
    ran = []

    async def run_turn(turn, emit, *, header_line):
        ran.append(turn)
        await asyncio.sleep(0.2)
        await spend.settle(turn.reservation_id, 1000)
        await conversations.release(turn.conversation_id)
        return agent.TurnResult(turn_id=None, outcome="ok", cost=1000)

    async def header(user_id, pinned, now=None, *, conversation_id=None):
        return f"[header {pinned}]"
    monkeypatch.setattr(agent, "run_turn", run_turn)
    monkeypatch.setattr(agent, "header", header)
    return ran


@pytest.fixture
def handed(monkeypatch):
    """Restate takes every command, and what it was told."""
    sent = []

    async def send(command, key, message, *, idempotency_key):
        sent.append((command.object, key, message))
        return True
    monkeypatch.setattr(flows_client, "send", send)
    return sent


async def _start(team, me, **has):
    now = _now()
    return await checkins._start(team.team_id, me.user_id, "morning", fantasy_day(now), now, manual=True, now=now, **has)


def _of(handed):
    """What Restate would ask the backend: the check-in's step, with its message."""
    (message,) = [m for obj, _, m in handed if obj == "Checkin"]
    return message


def test_a_day_calls_claude_only_when_its_board_asks_something_new(team, me, turns, handed, monkeypatch):
    """The morning runs, pre-lock's board asks nothing it didn't, and news then brings a question."""
    names = {102: "Steady Starter", 103: "Bench Bat", 104: "Bench Mate"}
    roster = [[pid, name, "SAS", "BE", "C", 24.0, [30.0], None, []] for pid, name in names.items()]
    swaps = [{"start": {"player_id": 103, "name": names[103]}, "sit": {"player_id": 102, "name": names[102]}, "gain": 9.0}]
    board = {"roster": {"columns": list(ROSTER_COLUMNS), "rows": roster}, "tonight": {"swaps": swaps}}
    read = []

    async def run_tool(name, raw, *, ctx=None, allowed=None):
        read.append((name, raw))
        return tools.ToolOutcome(json.dumps(board), is_error=False)
    monkeypatch.setattr(checkins, "run_tool", run_tool)
    monkeypatch.setattr(checkin_graph_runs, "client", lambda: JevClient("key", "typesafe/jev-1.14"))   # never asked: all sure
    Autopilot.create(team_id=team.team_id, user_id=me.user_id, active_since=_now())
    now = _now()

    def check_in(kind):
        handed.clear()
        checkin_id = asyncio.run(checkins._start(team.team_id, me.user_id, kind, fantasy_day(now), now, manual=False, now=_now()))
        outcome = asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome
        row = AiCheckin.get_by_id(checkin_id)
        if outcome == "done":       # what the stubbed turn would have stored: the board it opened with
            turn = AiTurn.create(conversation_id=row.conversation_id_id, user_id=me.user_id, message="", outcome="ok",
                                 results={"r1": {"tool": "get_checkin_board", "input": {}, "data": board}})
            AiCheckin.update(turn_id=turn.id).where(AiCheckin.id == checkin_id).execute()
            asyncio.run(checkin_graph_runs.beside(team.team_id, _now()))
        return outcome, row
    assert check_in("morning")[0] == "done" and read == []

    outcome, row = check_in("pre_lock")
    assert (outcome, row.state, row.reason, row.cost_micros) == ("skipped", "skipped", "nothing_new", 0)
    # No chat, nothing on the budget, no place in the day's cap, and what the graph made of it is kept
    assert row.conversation_id_id is None and AiConversation.select().count() == len(turns) == 1
    assert AiSpend.select().count() == 1
    assert asyncio.run(checkins._ran_since(team.team_id, now - timedelta(days=1), scheduled_only=True)) == 1
    assert [f["key"] for f in AiCheckinGraph.get(AiCheckinGraph.checkin_id == row.id).forks] == ["start:103"]

    swaps.append({"start": {"player_id": 104, "name": names[104]}, "sit": {"player_id": 102, "name": names[102]}, "gain": 8.0})
    outcome, row = check_in("night")
    assert outcome == "done" and row.conversation_id_id is not None and len(turns) == 2
    said = turns[1].message
    assert "- Start Bench Mate over Steady Starter (" in said and "Start Bench Bat" not in said
    assert turns[1].opened["get_checkin_board"].content == json.dumps(board) and len(read) == 2


def test_a_start_leaves_it_ready_and_its_step_runs_it(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    row = AiCheckin.get_by_id(checkin_id)
    assert (row.state, row.runs) == ("running", 0) and row.conversation_id_id is not None and turns == []
    assert handed == [("Checkin", checkin_id, RunCheckin(reservation_id=AiSpend.get().id))]
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "done"
    row = AiCheckin.get_by_id(checkin_id)
    assert (row.state, row.runs, row.cost_micros) == ("done", 1, 1000)
    assert turns[0].conversation_id == row.conversation_id_id and "cut it off" not in turns[0].message
    # Asked once more (its answer was lost): nothing left to do
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "over"
    assert len(turns) == 1 and AiSpend.select().count() == 1


def test_a_call_that_comes_again_waits_for_the_run_that_goes_on(team, me, turns, handed):
    async def go():
        checkin_id = await _start(team, me)
        first = asyncio.create_task(checkin_flow.run(checkin_id, _of(handed)))
        await asyncio.sleep(0.1)
        return [a.outcome for a in await asyncio.gather(first, checkin_flow.run(checkin_id, _of(handed)))]
    assert asyncio.run(go()) == ["done", "over"] and len(turns) == 1


def test_a_lock_that_stays_held_is_given_up_on(integration_db):
    async def go():
        async with locks.held(locks.CHECKIN, 7, wait_seconds=1):
            async with locks.held(locks.CHECKIN, 8, wait_seconds=1):    # another one's is free
                pass
            with pytest.raises(locks.StillHeld):
                async with locks.held(locks.CHECKIN, 7, wait_seconds=0.1):
                    pass
        async with locks.held(locks.CHECKIN, 7, wait_seconds=0.1):      # let go of with the body's end
            pass
    asyncio.run(go())


# A backend that runs the check-in as far as a logged change it sent and one it didn't, and is killed there
CHILD = textwrap.dedent("""
    import asyncio, sys
    from services.clients import flows_client
    from services.dime import agent, checkins
    from db.base import db_operation
    from db.models.ai_conversations import AiProposal
    from db.models.autopilot import AiDecision
    from datetime import datetime, timedelta, timezone

    @db_operation("test.decide")
    def decide(turn, team_id, summary, state):
        now = datetime.now(timezone.utc)
        chip = AiProposal.create(user_id=turn.user_id, conversation_id=turn.conversation_id, team_id=team_id,
                                 kind="lineup", day=1, scoring_period_id=20, nba_date=now.date(), reason="Plays",
                                 summary=summary, state=state, moves=[{"player_id": 1}],
                                 expires_at=now + timedelta(hours=8))
        AiDecision.create(checkin_id=turn.checkin_id, user_id=turn.user_id, team_id=team_id, area="lineup",
                          call="change", summary=summary, reason="Plays", proposal_id=chip.id)

    async def header(user_id, pinned, now=None, *, conversation_id=None):
        return "[header]"

    async def run_turn(turn, emit, *, header_line):
        turn.asked = True
        team_id = int(sys.argv[2])
        await decide(turn, team_id, "Start Victor Wembanyama", "sent")
        await decide(turn, team_id, "Bench Luke Kornet", "proposed")
        print("deciding", flush=True)
        await asyncio.sleep(60)

    agent.header, agent.run_turn = header, run_turn
    asyncio.run(checkins.run(int(sys.argv[1]), int(sys.argv[3])))
""")


def _killed_midway(checkin_id, team, message):
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(checkin_id), str(team.team_id),
                              str(message.reservation_id)], cwd=BACKEND, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "AUTOPILOT_CHECKIN_STAGGER_SECONDS": "0"})
    try:
        assert child.stdout is not None
        for line in child.stdout:
            if line.strip() == "deciding":
                break
        else:
            pytest.fail("the run never got to its turn")
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()


def test_one_whose_process_is_killed_is_run_again_and_told_what_it_had_done(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    _killed_midway(checkin_id, team, _of(handed))
    row = AiCheckin.get_by_id(checkin_id)
    assert (row.state, row.runs) == ("running", 1)
    before = row.stale_at

    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "done"
    row = AiCheckin.get_by_id(checkin_id)
    assert (row.state, row.runs) == ("done", 2) and row.stale_at > before
    (turn,) = turns
    assert turn.conversation_id == row.conversation_id_id and AiConversation.select().count() == 1
    assert "- change: Start Victor Wembanyama (sent)" in turn.message
    assert "- change: Bench Luke Kornet (no record that it was sent: check the roster)" in turn.message
    # The first run's budget stays charged in full (nobody knows what it spent), the second pays its own
    assert sorted(s.cost_micros for s in AiSpend.select()) == [1000, 1_000_000]


def _the_user_writes_in(conversation_id, me):
    """A turn of the user's own, begun once the claim of the run that died had lapsed."""
    AiConversation.update(busy_until=_now() - timedelta(seconds=1)).where(AiConversation.id == conversation_id).execute()
    pending = conversations.pending_turn("What happened?", _now())
    assert asyncio.run(conversations.claim(conversation_id, me.user_id, timedelta(minutes=5), pending))
    return AiConversation.get_by_id(conversation_id)


def test_one_run_again_while_the_user_writes_in_its_conversation_gets_its_own(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    AiCheckin.update(runs=1).where(AiCheckin.id == checkin_id).execute()
    first = AiCheckin.get_by_id(checkin_id).conversation_id_id
    theirs = _the_user_writes_in(first, me)
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "done"
    now = AiCheckin.get_by_id(checkin_id).conversation_id_id
    assert now != first and turns[0].conversation_id == now
    still = AiConversation.get_by_id(first)
    assert (still.pending, still.busy_until) == (theirs.pending, theirs.busy_until)


def test_a_turn_of_the_user_s_that_died_too_leaves_the_conversation_to_the_check_in(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    AiCheckin.update(runs=1).where(AiCheckin.id == checkin_id).execute()
    first = AiCheckin.get_by_id(checkin_id).conversation_id_id
    _the_user_writes_in(first, me)
    AiConversation.update(busy_until=_now() - timedelta(seconds=1)).where(AiConversation.id == first).execute()
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "done"
    assert AiCheckin.get_by_id(checkin_id).conversation_id_id == first == turns[0].conversation_id


def test_a_check_in_that_takes_its_process_down_every_time_ends(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    AiCheckin.update(runs=2).where(AiCheckin.id == checkin_id).execute()
    conversation_id = AiCheckin.get_by_id(checkin_id).conversation_id_id
    theirs = _the_user_writes_in(conversation_id, me)
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "failed"
    row = AiCheckin.get_by_id(checkin_id)
    assert (row.state, row.reason) == ("failed", "cut_off") and turns == []
    assert asyncio.run(checkins._busy(team.team_id)) is False       # and the team is free
    assert AiConversation.get_by_id(conversation_id).busy_until == theirs.busy_until        # the user's turn goes on


def test_one_given_up_on_meanwhile_isn_t_run(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    AiCheckin.update(stale_at=_now() - timedelta(seconds=1)).where(AiCheckin.id == checkin_id).execute()
    assert asyncio.run(checkins.sweep_team(team.team_id, _now())) == [checkin_id]
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "over" and turns == []
    assert AiSpend.select().count() == 0        # it never began, so its budget is given back


def test_one_that_died_and_was_given_up_on_stays_charged(team, me, turns, handed):
    checkin_id = asyncio.run(_start(team, me))
    AiCheckin.update(stale_at=_now() - timedelta(seconds=1), runs=1).where(AiCheckin.id == checkin_id).execute()
    assert asyncio.run(checkins.sweep_team(team.team_id, _now())) == [checkin_id]
    assert asyncio.run(checkin_flow.run(checkin_id, _of(handed))).outcome == "over"
    assert [s.cost_micros for s in AiSpend.select()] == [1_000_000]


WEMBY, KORNET, DUNN = 5104157, 3064560, 2990992


class _FirstRun:
    """A check-in whose first run was cut off, and what it left behind."""

    def __init__(self, team, me):
        self.team, self.me = team, me
        self.id = asyncio.run(_start(team, me))
        AiCheckin.update(runs=1).where(AiCheckin.id == self.id).execute()
        self.row = AiCheckin.get_by_id(self.id)

    def decided(self, add=WEMBY, drop=KORNET, *, kind="transaction", state="proposed", **kw):
        chip = AiProposal.create(user_id=self.me.user_id, conversation_id=self.row.conversation_id_id,
                                 team_id=self.team.team_id, kind=kind, day=1, scoring_period_id=20,
                                 nba_date=self.row.nba_date, add_player_id=add, add_name="Victor Wembanyama",
                                 drop_player_id=drop, drop_name="Luke Kornet", reason="Plays", summary="Add Wemby",
                                 state=state, expires_at=_now() + timedelta(hours=8), **kw)
        AiDecision.create(checkin_id=self.id, user_id=self.me.user_id, team_id=self.team.team_id, area="adds_drops",
                          call="change", summary="Add Wemby", reason="Plays", proposal_id=chip)
        return chip

    def wrote(self, chip=None, *, add=WEMBY, drop=KORNET, source="autopilot", status=None, error=None):
        """The write's own record, as the door leaves it: named on its chip, and in flight until it is
        settled."""
        moves = [{"player_id": add, "action": "add", "name": "Wemby"}, {"player_id": drop, "action": "drop", "name": "Kornet"}]
        audit_id = _note(self.me.user_id, self.team.team_id, self.row.nba_date, 20, source, moves, "k",
                                 kind="transaction")
        if chip is not None:
            asyncio.run(proposals.name_write(chip.id, self.id, self.row.runs, audit_id))
        if status is not None:
            _settle(audit_id, status, error=error)
        return audit_id

    def scheduling(self, chip, by_dime=True):
        """A pickup's command as it goes out: an id taken, named on its chip, and nothing stored yet."""
        req = SchedulePickup(user_id=self.me.user_id, team_id=self.team.team_id, add_player_id=WEMBY,
                             add_name="Victor Wembanyama", drop_player_id=chip.drop_player_id, scoring_period_id=20,
                             nba_date=self.row.nba_date, not_before_at=_now(), made_by_autopilot=by_dime)
        pickup_id = pickup_flow._next_id()
        asyncio.run(proposals.name_pickup(chip.id, self.id, self.row.runs, pickup_id))
        return pickup_id, req

    def run_again(self, handed):
        assert asyncio.run(checkin_flow.run(self.id, _of(handed))).outcome == "done"

    def adds(self):
        return asyncio.run(acting._adds_sent(self.team.team_id, self.row.nba_date, self.row.nba_date))


@pytest.fixture
def first_run(team, me, turns, handed):
    return _FirstRun(team, me)


@pytest.mark.parametrize("state", ["proposed", "dismissed", "sent"])
@pytest.mark.parametrize("status, words", [("applied", ""), ("applied_unverified", ", not yet confirmed")])
def test_an_add_espn_took_before_the_run_died_is_sent_and_counted(first_run, turns, handed, status, words, state):
    chip = first_run.decided(state=state)       # sent: it died after the chip was marked, before the log was written
    audit_id = first_run.wrote(chip, status=status)
    first_run.run_again(handed)
    assert "- change: Add Wemby (sent)" in turns[0].message
    chip = AiProposal.get_by_id(chip.id)
    assert (chip.state, chip.audit_id) == ("sent", audit_id)
    action = AutopilotAction.get()
    assert (action.proposal_id_id, action.checkin_id_id, action.outcome, action.rule, action.audit_id, action.adds,
            action.capability) == (chip.id, first_run.id, "sent", None, audit_id, 1, "daily_actions")
    assert action.message == f"Sent by Dime: Added Victor Wembanyama, Dropped Luke Kornet{words}"
    assert first_run.adds() == 1


@pytest.mark.parametrize("left, why", [
    ({}, "cut off before ESPN answered"), ({"status": "failed", "error": MAY_BE_MADE}, "ESPN didn't answer")])
def test_an_add_still_on_its_way_to_espn_counts_as_made_and_stays_the_user_s_to_send(first_run, turns, handed, left, why):
    chip = first_run.decided()
    first_run.wrote(chip, **left)
    first_run.run_again(handed)
    assert "- change: Add Wemby (sent, but its answer never came: it counts as made)" in turns[0].message
    action = AutopilotAction.get()
    assert (action.outcome, action.rule) == ("sent", "unconfirmed") and why in action.message
    assert AiProposal.get_by_id(chip.id).state == "proposed" and first_run.adds() == 1


def test_an_add_espn_never_answered_counts_as_made_at_once(first_run, monkeypatch):
    """With no restart in between, so that the caps are right for the check-in's next move already."""
    chip = first_run.decided()
    Autopilot.create(team_id=first_run.team.team_id, user_id=first_run.me.user_id, autopilot=True)

    async def allowed(*_):
        return None

    async def send(*_):
        await run_db("test", first_run.wrote, chip, status="failed", error=MAY_BE_MADE)
        raise RosterWriteUnknown()

    monkeypatch.setattr(acting, "blocked_by", allowed)
    monkeypatch.setattr(acting, "_send", send)
    decision = AiDecision.get(AiDecision.proposal_id == chip.id)
    verdict = asyncio.run(acting.commit(first_run.me.user_id, first_run.row, decision.id, chip.id))
    chip = AiProposal.get_by_id(chip.id)
    assert (verdict.outcome, verdict.rule) == ("sent", "unconfirmed") and "ESPN didn't answer" in verdict.message
    assert verdict.audit_id == chip.audit_id == AutopilotAction.get().audit_id is not None
    assert chip.state == "proposed" and first_run.adds() == 1


@pytest.mark.parametrize("cut_off", [False, True], ids=["no answer came", "the check-in ran out of time"])
@pytest.mark.parametrize("stored", [True, False])
def test_a_pickup_whose_answer_never_came_is_sent_or_never_made(first_run, monkeypatch, stored, cut_off):
    """Restate has its command, maybe: the table decides at once, so what Dime records is what becomes of the pickup."""
    chip = first_run.decided(kind=proposals.SCHEDULED)
    Autopilot.create(team_id=first_run.team.team_id, user_id=first_run.me.user_id, autopilot=True)
    out = []

    async def allowed(*_):
        return None

    async def send(*_):
        out.append(await run_db("test", first_run.scheduling, chip))
        if stored:
            await pickup_flow.write(*out[0])
        if cut_off:
            await asyncio.sleep(60)
        raise flows_client.FlowsUnavailable()

    monkeypatch.setattr(acting, "blocked_by", allowed)
    monkeypatch.setattr(acting, "_send", send)
    decision = AiDecision.get(AiDecision.proposal_id == chip.id)

    async def commit():
        async with asyncio.timeout(0.5 if cut_off else None):
            return await acting.commit(first_run.me.user_id, first_run.row, decision.id, chip.id)

    with pytest.raises(TimeoutError) if cut_off else nullcontext():
        assert asyncio.run(commit()).outcome == ("sent" if stored else "failed")
    asyncio.run(pickup_flow.write(*out[0]))                     # the command, or a rerun of its step, gets there late
    pickup = ScheduledPickup.get_by_id(out[0][0])
    assert pickup.status == ("pending" if stored else "cancelled")
    assert first_run.adds() == (1 if stored else 0)
    assert AiProposal.get_by_id(chip.id).state == ("sent" if stored else "proposed")
    assert [a.outcome for a in AutopilotAction.select()] == (["sent"] if stored else [] if cut_off else ["failed"])


@pytest.mark.parametrize("error, verdict", [(flows_client.FlowsUnavailable(), ("sent", "unconfirmed")),
                                            (flows_client._untaken(), ("failed", "FLOWS_UNAVAILABLE"))], ids=["maybe", "never"])
def test_a_lane_that_may_have_started_isn_t_called_a_failure(first_run, monkeypatch, error, verdict):
    chip = first_run.decided(add=None, drop=None, kind=proposals.LANE, action={"op": "start", "holder": {"espn_id": KORNET}})
    Autopilot.create(team_id=first_run.team.team_id, user_id=first_run.me.user_id, autopilot=True)

    async def allowed(*_):
        return None

    async def send(*_):
        raise error
    monkeypatch.setattr(acting, "blocked_by", allowed)
    monkeypatch.setattr(acting, "_send", send)
    decision = AiDecision.get(AiDecision.proposal_id == chip.id)
    got = asyncio.run(acting.commit(first_run.me.user_id, first_run.row, decision.id, chip.id))
    assert (got.outcome, got.rule) == verdict
    assert AiProposal.get_by_id(chip.id).state == "proposed"


def test_an_add_espn_refused_isn_t_tried_again(first_run, turns, handed):
    first_run.wrote(first_run.decided(), status="rejected", error="Your roster is full")
    first_run.run_again(handed)
    assert "(not sent, refused: ESPN refused it: Your roster is full; left as a chip for the user)" in turns[0].message
    assert first_run.adds() == 0


def test_an_add_that_never_went_out_can_still_be_made(first_run, turns, handed):
    first_run.decided()
    first_run.wrote(status="applied")                           # the same move, sent for another chip
    first_run.run_again(handed)
    assert "- change: Add Wemby (no record that it was sent: check the roster)" in turns[0].message
    assert AutopilotAction.select().count() == 0


def test_an_add_the_second_run_makes_in_place_of_one_that_never_went_out_counts_once(first_run, turns, handed):
    first_run.decided()                                         # died before it was sent
    again = first_run.decided()                                 # the second run's chip for the same move
    audit_id = first_run.wrote(again, status="applied")
    first_run.run_again(handed)                                 # what a run after that one makes of both
    assert first_run.adds() == 1
    assert [(a.proposal_id_id, a.audit_id) for a in AutopilotAction.select()] == [(again.id, audit_id)]


def test_a_chip_the_user_sent_themselves_isn_t_dime_s(first_run, turns, handed):
    first_run.wrote(first_run.decided(state="sent"), source="manual", status="applied")
    theirs = first_run.decided(kind="scheduled", state="sent")
    pickup_flow._store(*first_run.scheduling(theirs, by_dime=False), _now())
    first_run.run_again(handed)
    assert AutopilotAction.select().count() == 0 and ScheduledPickup.get().status == "pending"


def test_a_pickup_dime_scheduled_before_the_run_died_is_sent_and_counted(first_run, turns, handed):
    chip = first_run.decided(kind="scheduled")
    other = first_run.decided(kind="scheduled", drop=DUNN)      # the same add for another drop, never sent
    pickup_id, req = first_run.scheduling(chip)
    pickup_flow._store(pickup_id, req, _now())
    first_run.run_again(handed)
    assert "- change: Add Wemby (sent)" in turns[0].message
    chip, other = AiProposal.get_by_id(chip.id), AiProposal.get_by_id(other.id)
    assert (chip.state, chip.pickup_id) == ("sent", pickup_id) and first_run.adds() == 1
    assert (other.state, other.pickup_id) == ("proposed", None)
    assert asyncio.run(acting._pickup_committed_under(pickup_id))[0] == "daily_actions"


def test_a_pickup_made_before_its_action_is_written_counts_under_its_chip_s_automation(first_run):
    pickup_id, _ = first_run.scheduling(first_run.decided(kind="scheduled"))
    assert asyncio.run(acting._committed_under(pickup_id)) == ("daily_actions", None)
    assert asyncio.run(acting._committed_under(pickup_id + 1)) == (None, None)


def test_a_run_that_is_cut_off_settles_the_chip_it_was_sending_alone(first_run):
    """The next run settles the other, and the one that is cut off mustn't decide what it isn't sending."""
    sending, other = first_run.decided(), first_run.decided(kind="scheduled", drop=DUNN)
    first_run.wrote(sending, status="applied")
    pickup_id, req = first_run.scheduling(other)
    asyncio.run(acting._settle_ours(first_run.row, sending.id))
    assert [a.proposal_id_id for a in AutopilotAction.select()] == [sending.id]
    assert ScheduledPickup.get_or_none(ScheduledPickup.id == pickup_id) is None
    asyncio.run(acting.settle_cut_off(first_run.row))
    assert ScheduledPickup.get_by_id(pickup_id).status == "cancelled"


def test_a_pickup_still_on_its_way_to_be_stored_never_is(first_run, turns, handed):
    """Gofer has taken the command and nothing is stored yet: the second run may make another add in its place,
    so this one must not turn up after."""
    chip = first_run.decided(kind="scheduled")
    pickup_id, req = first_run.scheduling(chip)
    first_run.run_again(handed)
    assert "(no record that it was sent: check the roster)" in turns[0].message and first_run.adds() == 0
    answer = asyncio.run(pickup_flow.write(pickup_id, req))     # the command's step, after all
    assert answer.due_at is None and ScheduledPickup.get_by_id(pickup_id).status == "cancelled"
    assert AiProposal.get_by_id(chip.id).state == "proposed"


def test_what_the_first_run_sent_is_counted_when_there_is_no_second(first_run, turns, handed):
    first_run.wrote(first_run.decided(), status="applied")
    AiCheckin.update(runs=2).where(AiCheckin.id == first_run.id).execute()
    assert asyncio.run(checkin_flow.run(first_run.id, _of(handed))).outcome == "failed" and turns == []
    assert first_run.adds() == 1


def test_a_check_in_doesn_t_go_on_when_it_can_t_tell_what_was_sent(first_run, turns, handed, monkeypatch):
    async def unread(audit_id):
        raise RuntimeError("the database is gone")
    first_run.wrote(first_run.decided())
    monkeypatch.setattr(acting, "_write_of", unread)
    assert asyncio.run(checkin_flow.run(first_run.id, _of(handed))).outcome == "failed" and turns == []


def test_a_run_that_lives_on_after_another_took_over_decides_nothing_more(team, me, turns, handed):
    """Its lock went with its database session, and its caller with the network: it isn't dead, but a second
    run has begun."""
    checkin_id = asyncio.run(_start(team, me))
    for run in (1, 2):
        assert asyncio.run(checkins._begin(checkin_id, _now())).runs == run
    call = decisions.LogDecisionInput(team_id=team.team_id, area="lineup", automation="auto_lineup", call="hold",
                                      summary="Keep the fill", reason="Everyone plays")
    with pytest.raises(AppError, match="no longer running"):
        asyncio.run(decisions.log_decision(me.user_id, checkin_id, call, run=1))
    asyncio.run(checkins._settle(checkin_id, "done", None, None, 1000, _now(), run=1))
    assert AiCheckin.get_by_id(checkin_id).state == "running"       # the second run's to close
    asyncio.run(decisions.log_decision(me.user_id, checkin_id, call, run=2))
    asyncio.run(checkins._settle(checkin_id, "done", None, None, 1000, _now(), run=2))
    assert AiCheckin.get_by_id(checkin_id).state == "done" and AiDecision.select().count() == 1


def test_a_run_that_lives_on_after_another_took_over_sends_nothing_more(first_run):
    """It had logged the move and was reading ESPN's board, with nothing named yet for the second run to find."""
    add, pickup = first_run.decided(), first_run.decided(kind="scheduled")
    assert asyncio.run(checkins._begin(first_run.id, _now())).runs == 2
    for chip, send in ((add, first_run.wrote), (pickup, first_run.scheduling)):
        with pytest.raises(proposals.TakenOver):
            send(chip)
        chip = AiProposal.get_by_id(chip.id)
        assert (chip.audit_id, chip.pickup_id) == (None, None)


def test_a_run_that_takes_over_waits_for_a_move_being_named(first_run):
    """So it reads the name, whichever of the two came first by a hair."""
    chip = first_run.decided()
    other = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        with other.cursor() as cursor:          # the first run, halfway through naming its write
            cursor.execute("SELECT id FROM usr.ai_checkins WHERE id = %s FOR UPDATE", (first_run.id,))
            cursor.execute("UPDATE usr.ai_proposals SET audit_id = 88 WHERE id = %s", (chip.id,))
            with ThreadPoolExecutor(1) as pool:
                begun = pool.submit(lambda: asyncio.run(checkins._begin(first_run.id, _now())))
                with pytest.raises(TimeoutError):
                    begun.result(timeout=0.5)
                other.commit()
                assert begun.result(timeout=5).runs == 2
    finally:
        other.close()
    assert AiProposal.get_by_id(chip.id).audit_id == 88


def test_what_became_of_each_call(team, me, handed):
    checkin_id = asyncio.run(_start(team, me))
    row = AiCheckin.get_by_id(checkin_id)

    def decide(summary, state=None, outcome=None, message=""):
        chip = None
        if state is not None:
            chip = AiProposal.create(user_id=me.user_id, conversation_id=row.conversation_id_id, team_id=team.team_id,
                                     kind="lineup", day=1, scoring_period_id=20, nba_date=row.nba_date, reason="r",
                                     summary=summary, state=state, moves=[{"player_id": 1}],
                                     expires_at=_now() + timedelta(hours=8))
        AiDecision.create(checkin_id=checkin_id, user_id=me.user_id, team_id=team.team_id, area="lineup",
                          call="hold" if state is None else "change", summary=summary, reason="r", proposal_id=chip)
        if outcome is not None:
            AutopilotAction.create(team_id=team.team_id, user_id=me.user_id, checkin_id=checkin_id, proposal_id=chip,
                                   capability="lineup", kind="lineup", nba_date=row.nba_date, outcome=outcome,
                                   message=message)
    decide("Keep the fill")
    decide("Start Wemby", "sent", "sent", "Sent to ESPN")
    decide("Add Herb Jones", "proposed", "refused", "ESPN said the roster is full")
    decide("Drop Kris Dunn", "shadow")
    decide("Bench Luke Kornet", "proposed")
    assert asyncio.run(checkins._calls_so_far(checkin_id)) == [
        "- hold: Keep the fill",
        "- change: Start Wemby (sent)",
        "- change: Add Herb Jones (not sent, refused: ESPN said the roster is full)",
        "- change: Drop Kris Dunn (logged, not sent)",
        "- change: Bench Luke Kornet (no record that it was sent: check the roster)",
    ]
