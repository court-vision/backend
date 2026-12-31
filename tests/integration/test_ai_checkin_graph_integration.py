"""
Integration: the decision graph beside the check-ins (services/dime/checkin_graph_runs.py, migration 0087)
over the real tables: which check-ins it takes, what it keeps of each, and what happens when Jev is down.
Jev itself is stood in for.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from cv_core.db.models.nba.players import Player
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.jev import Decision
from cv_core.nba_calendar import fantasy_day
from db.models.ai_conversations import AiConversation, AiProposal, AiTurn
from db.models.autopilot import AiCheckin, AiCheckinGraph, AiDecision, AutopilotEvent
from services.dime import checkin_graph, checkin_graph_runs, checkins, events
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


def _looked_at(team, now=NOW):
    return asyncio.run(checkin_graph_runs.looked_at(team.team_id, now))


def _quiet(team, **kw):
    """A check-in that was skipped with nothing new to decide."""
    row = _checkin(team, state="skipped", **kw)
    AiCheckin.update(reason=checkins.QUIET, turn_id=None, conversation_id=None).where(AiCheckin.id == row.id).execute()
    return row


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


def test_what_claude_has_looked_at_goes_back_to_its_last_morning(team, jev):
    assert _looked_at(team) is None                         # no morning yet: whatever is due runs
    _checkin(team, ago=timedelta(hours=40))
    assert _looked_at(team) is None                         # nor one that is too long ago to count
    _checkin(team, ago=timedelta(hours=9))
    assert _looked_at(team) == set()                        # its graph isn't kept yet, so all of it is new
    _beside(team)
    question = json.dumps(["start:103", {"sit": 102, "start": 103}])
    assert _looked_at(team) == {question}
    # Yesterday's questions are yesterday's: a new morning starts afresh, on what it held itself
    AiCheckinGraph.delete().execute()
    jev.answer = 0.1
    _checkin(team, kind="weekly")
    _beside(team)
    assert _looked_at(team) == set()
    # and one after it adds what it was asked
    jev.answer = 0.9
    _checkin(team, kind="event", ago=timedelta(minutes=5))
    _beside(team)
    assert _looked_at(team) == {question}
    # A morning that failed or was missed leaves the day without a look, whatever the day before's held
    for state in ("failed", "missed"):
        gone = _checkin(team, state=state, ago=timedelta(minutes=2))
        assert _looked_at(team) is None
        gone.delete_instance()


def test_a_check_in_with_nothing_new_is_kept_and_is_no_look_of_claude_s(team, jev):
    _checkin(team, ago=timedelta(hours=9))
    due = _checkin(team, kind="night", state="running")
    board = checkin_graph.Board(BOARD, NOW, ())

    def before(seen, news=()):
        return asyncio.run(checkin_graph_runs.before(due.id, board, seen, news))
    assert [f.key for f in before(set())] == ["start:103"] and _kept() == {}
    _beside(team)
    assert [f.key for f in before(_looked_at(team), {102})] == ["start:103"] and due.id not in _kept()
    assert before(_looked_at(team)) == []
    row = _kept()[due.id]
    assert [(f["key"], f["pick"]) for f in row.forks] == [("start:103", "change")]
    assert (row.calls, row.missed, row.same, row.differs, row.asked, row.cost_micros) == ([], [], 0, 0, 0, 38)
    AiCheckin.update(state="skipped", reason=checkins.QUIET).where(AiCheckin.id == due.id).execute()
    AiCheckinGraph.delete().where(AiCheckinGraph.checkin_id != due.id).execute()
    assert _looked_at(team) == set()                        # only what Claude ran counts
    # What can't be told runs: news that wasn't read isn't no news, and Jev may be down
    asked = len(jev.asked)
    board = checkin_graph.Board({**BOARD, "unread": ["news: call get_news"]}, NOW, ())
    assert before(set()) is None and len(jev.asked) == asked
    board, jev.answer = checkin_graph.Board(BOARD, NOW, ()), None
    assert before(set()) is None


def test_news_that_raised_nothing_waits_for_the_next_check_in_that_runs(team, jev):
    Player.create(id=102, name="Steady Starter", name_normalized="steady starter")

    def heard(checkin, name):
        AutopilotEvent.create(team_id=team.team_id, user_id=team.user_id_id, player_id=102, nba_date=fantasy_day(NOW),
                              source="news", summary=name, received_at=NOW, state="taken", checkin_id=checkin.id,
                              news_item_id=checkin.id)

    def told(checkin):
        return [e.summary for e in asyncio.run(events.passed_over(team.team_id, checkin.id))]
    heard(_quiet(team, kind="event", ago=timedelta(hours=9)), "before the morning")
    ran = _checkin(team, ago=timedelta(hours=8))
    heard(ran, "the morning's own")
    heard(_quiet(team, kind="event", ago=timedelta(hours=7)), "a quiet one")
    _checkin(team, kind="ask", ago=timedelta(hours=6))          # an ask hears of no news
    heard(_checkin(team, kind="event", state="failed", ago=timedelta(hours=5)), "a failed one's own")
    now = _checkin(team, kind="pre_lock", state="running")
    assert told(now) == ["a quiet one"] and told(ran) == ["before the morning"]


def test_the_morning_is_owed_only_a_night_follow_up_that_was_quiet(team, jev):
    today = fantasy_day(NOW)
    owed = lambda: asyncio.run(checkins._follow_up_owed(team.team_id, today))
    ran = _checkin(team, kind="night")
    AiCheckin.update(nba_date=today - timedelta(days=1)).where(AiCheckin.id == ran.id).execute()
    assert owed() is False
    AiCheckin.update(state="skipped", reason="budget").where(AiCheckin.id == ran.id).execute()
    assert owed() is False
    AiCheckin.update(reason=checkins.QUIET).where(AiCheckin.id == ran.id).execute()
    assert owed() is True


def test_a_deleted_check_in_takes_its_graph_with_it(team, jev):
    done = _checkin(team)
    _beside(team)
    done.delete_instance()
    assert _kept() == {}
