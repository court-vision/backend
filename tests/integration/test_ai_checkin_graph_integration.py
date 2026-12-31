"""
Integration: the decision graph beside the check-ins (services/dime/checkin_graph_runs.py, migration 0087)
over the real tables: which check-ins it takes, what it keeps of each, and what happens when Jev is down.
Jev itself is stood in for.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.jev import Decision
from cv_core.nba_calendar import fantasy_day
from db.models.ai_conversations import AiConversation, AiProposal, AiTurn
from db.models.autopilot import AiCheckin, AiCheckinGraph, AiDecision
from services.dime import checkin_graph, checkin_graph_runs
from services.dime.checkin_board import NAME, ROSTER_COLUMNS

pytestmark = pytest.mark.integration

NOW = datetime.now(timezone.utc)
STARTER, BENCH = {"player_id": 102, "name": "Steady Starter"}, {"player_id": 103, "name": "Bench Bat"}
BOARD = {
    "roster": {"columns": list(ROSTER_COLUMNS), "rows": [
        [102, "Steady Starter", "SAS", "UT", "C", 23.0, [30.0], None, []],
        [103, "Bench Bat", "SAS", "BE", "C", 24.0, [32.0], None, []]]},
    "players": {"line_columns": ["line", "games", "min", "fpts"], "players": [
        {**p, "lines": [["last_10", 10, 30.0, 25.0]]} for p in (STARTER, BENCH)]},
    "tonight": {"fill": [], "to_ir": [], "swaps": [{"start": BENCH, "sit": STARTER, "slot": "UT", "gain": 2.0}]},
}


class FakeJev:
    """Answers every question with one probability, or fails."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.asked = []
        self.answer = 0.9
        self.cost = 0.000038

    def decide(self, state, questions):
        self.asked.append((state, questions))
        if self.answer is None:
            return Decision.failed("timeout")
        return Decision(ok=True, model="typesafe/jev-1.14-20261014", input_tokens=900, cost_usd=self.cost, status_code=200,
                        answers={name: {"type": "noul", "noul": self.answer} for name in questions})


@pytest.fixture
def jev(monkeypatch):
    fake = FakeJev()
    monkeypatch.setattr(checkin_graph_runs, "client", lambda: fake)
    return fake


def _team(name="Atlas"):
    user = User.create(email=f"{name}@courtvision.dev", clerk_user_id=f"user_{name}", created_at=NOW)
    info = {"provider": "espn", "league_id": 1001, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"1001{name}", league_info=json.dumps(info))


@pytest.fixture
def team(integration_db):
    return _team()


def _checkin(team, *, kind="morning", state="done", results=None, ago=timedelta(hours=1), started=None):
    conv = AiConversation.create(user_id=team.user_id_id, team_id=team.team_id, kind="checkin", title="Morning")
    opening = {"r1": {"tool": NAME, "input": {"team_id": team.team_id}, "data": BOARD}}
    turn = AiTurn.create(conversation_id=conv.id, user_id=team.user_id_id, message="", outcome="ok",
                         results=opening if results is None else results)
    at = started or NOW - ago
    return AiCheckin.create(team_id=team.team_id, user_id=team.user_id_id, kind=kind, nba_date=fantasy_day(at), due_at=at,
                            started_at=at, state=state, manual=True, conversation_id=conv.id, turn_id=turn.id)


def _change(checkin, **chip):
    row = AiProposal.create(user_id=checkin.user_id_id, conversation_id=checkin.conversation_id_id, team_id=checkin.team_id_id,
                            day=1, scoring_period_id=20, nba_date=fantasy_day(checkin.started_at), reason="Form", state="shadow",
                            summary="A change", expires_at=NOW, **chip)
    AiDecision.create(checkin_id=checkin.id, user_id=checkin.user_id_id, team_id=checkin.team_id_id, area="lineup",
                      call="change", summary="A change", reason="Form", proposal_id=row.id)


def _beside(team):
    return asyncio.run(checkin_graph_runs.beside(team.team_id, NOW))


def _kept():
    return {row.checkin_id_id: row for row in AiCheckinGraph.select()}


def test_a_check_in_is_worked_out_once_beside_what_it_did(team, jev):
    done = _checkin(team)
    _change(done, kind="lineup", moves=[{"nba_player_id": 103, "role": "start", "to_slot": "UT"},
                                        {"nba_player_id": 102, "role": "bench", "to_slot": "BE"}])
    _change(done, kind="transaction", add_player_id=9, add_nba_id=201, add_name="Free Guy")
    AiDecision.create(checkin_id=done.id, user_id=team.user_id_id, team_id=team.team_id, area="other", call="hold",
                      summary="Nothing else", reason="Quiet")
    assert _beside(team) == 1 and _beside(team) == 0
    row = _kept()[done.id]
    assert row.forks == [{"key": "start:103", "asks": "Start Bench Bat over Steady Starter", "by": "jev", "pick": "change",
                          "move": {"start": 103, "sit": 102}, "why": "+2.0, 7% of the starter's night", "chance": 0.9,
                          "result": "same"}]
    assert [{k: c[k] for k in ("start", "sit", "add") if k in c} for c in row.calls] == [{"start": [103], "sit": [102]}, {"add": 201}]
    # The board had no free agents on it, so nothing in the graph could have made that add
    assert (row.missed, row.same, row.differs, row.asked) == (["add 201"], 1, 0, 0)
    assert (row.version, row.model, row.input_tokens, row.cost_micros) == (
        checkin_graph.VERSION, "typesafe/jev-1.14-20261014", 900, 38)
    assert len(jev.asked) == 1


def test_a_check_in_two_runs_work_out_at_once_is_kept_and_counted_once(team, jev, monkeypatch):
    done = _checkin(team)
    decide = jev.decide

    def meanwhile(state, questions):
        monkeypatch.setattr(jev, "decide", decide)
        assert _beside(team) == 1              # the other run, while this one waits on Jev
        return decide(state, questions)
    monkeypatch.setattr(jev, "decide", meanwhile)
    assert _beside(team) == 0 and list(_kept()) == [done.id]


def test_a_request_of_unknown_cost_is_not_kept_as_free(team, jev):
    jev.cost = None
    first = _checkin(team)
    assert _beside(team) == 1 and _kept()[first.id].cost_micros is None


def test_only_finished_check_ins_that_opened_with_a_board_are_taken(team, jev):
    other = _team("Rival")
    _checkin(other)
    for row in ({"kind": "ask"}, {"state": "failed"}, {"ago": timedelta(days=20)}, {"results": {}},
                {"results": {"r1": {"tool": "get_lineup", "input": {}, "data": {}}}}):
        _checkin(team, **row)
    assert _beside(team) == 0 and _kept() == {}


def test_one_that_was_run_again_is_left_out(team, jev):
    """Its calls were made from two boards, and only the second run's is kept."""
    once, again = _checkin(team), _checkin(team)
    for row, runs in ((once, 1), (again, 2)):
        AiCheckin.update(runs=runs).where(AiCheckin.id == row.id).execute()
    assert _beside(team) == 1 and list(_kept()) == [once.id]


def test_a_day_without_jev_is_made_up_and_new_rules_work_the_past_out_again(team, jev, monkeypatch):
    first, second = _checkin(team, ago=timedelta(hours=9)), _checkin(team)
    jev.answer = None
    assert _beside(team) == 0 and len(jev.asked) == 1 and _kept() == {}        # one failure is enough to stop at
    jev.answer = 0.5
    assert _beside(team) == 2
    assert {i: r.forks[0]["pick"] for i, r in _kept().items()} == {first.id: "claude", second.id: "claude"}
    assert _kept()[first.id].asked == 1
    monkeypatch.setattr(checkin_graph, "VERSION", checkin_graph.VERSION + 1)
    assert _beside(team) == 2 and AiCheckinGraph.select().count() == 4


def test_without_a_key_nothing_is_read_or_kept(team, monkeypatch):
    monkeypatch.setattr(checkin_graph_runs.settings, "openrouter_api_key", None)
    _checkin(team)
    assert _beside(team) == 0 and _kept() == {}


def test_a_deleted_check_in_takes_its_graph_with_it(team, jev):
    done = _checkin(team)
    _beside(team)
    done.delete_instance()
    assert _kept() == {}
