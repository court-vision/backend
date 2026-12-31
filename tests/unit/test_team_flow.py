"""
services/steps/team_flow.py: a look at a team Dime runs, and the word that its check-in has ended. The check-ins, the
events and Restate are stubbed; they run on a real Postgres in tests/integration/test_teams_in_flows_integration.py.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from schemas.flows import TEAM_LOOK, LookAtTeam, VerdictKey
from services.steps import ask_flow, team_flow
from services.clients import flows_client
from services.moves import pre_game
from services.dime import checkins, events

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
NEXT = NOW + timedelta(hours=9)
NIGHT = date(2026, 12, 23)
WEMBY = 1641705


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def team(monkeypatch):
    s = SimpleNamespace(calls=[], dead=[], received={"off": False, "recorded": 1, "started": []},
                        ran={"started": [], "missed": 0, "skipped": 0}, due=NEXT, sent=[],
                        before_tip=pre_game.Looked([], None),
                        row=SimpleNamespace(paused_at=None, next_checkin_at=NEXT))

    async def sweep_team(team_id, now):
        s.calls.append("sweep")
        return s.dead

    async def receive(team_id, verdicts, news, now=None):
        s.calls.append(("receive", team_id, verdicts, news))
        return s.received

    async def run_due(team_id, now=None):
        s.calls.append(("run_due", team_id))
        if isinstance(s.ran, Exception):
            raise s.ran
        return s.ran

    async def run_db(name, fn, *args):
        s.calls.append(name)
        return s.due

    async def before_tip(team_id):
        s.calls.append("before_tip")
        return s.before_tip

    async def freed(team_id, checkin_id):
        s.calls.append(("asks", team_id, checkin_id))

    async def autopilot_row(team_id):
        if isinstance(s.row, Exception):
            raise s.row
        return s.row

    async def send(command, key, message, *, idempotency_key):
        s.sent.append((command, key, idempotency_key))
        return True

    monkeypatch.setattr(checkins, "sweep_team", sweep_team)
    monkeypatch.setattr(checkins, "run_due", run_due)
    monkeypatch.setattr(checkins, "_autopilot_row", autopilot_row)
    monkeypatch.setattr(events, "receive", receive)
    monkeypatch.setattr(team_flow, "run_db", run_db)
    monkeypatch.setattr(pre_game, "look", before_tip)
    monkeypatch.setattr(ask_flow, "freed", freed)
    monkeypatch.setattr(flows_client, "send", send)
    return s


def started(kind):
    return checkins.Started(7, 21, kind, NIGHT)


def test_a_look_on_time_runs_what_is_due_and_answers_when_to_look_next(team):
    team.ran["started"] = [started("morning")]
    got = run(team_flow.look(21, LookAtTeam(verdicts=[], news=[])))
    assert team.calls == ["sweep", ("run_due", 21), "team_flow.next_look", "before_tip"]
    assert got.due_at == NEXT and got.did == "started a morning check-in"


def test_what_came_in_is_recorded_before_the_schedule_has_its_turn(team):
    """So a check-in that is due anyway takes it, rather than another starting for it."""
    team.received["started"] = [started("event")]
    got = run(team_flow.look(21, LookAtTeam(verdicts=[VerdictKey(player_id=WEMBY, game_date=NIGHT)], news=[40])))
    assert team.calls[1:3] == [("receive", 21, [(WEMBY, NIGHT)], [40]), ("run_due", 21)]
    assert got.did == "recorded 1 event(s); started a event check-in"


def test_a_check_in_whose_process_died_is_given_up_on_and_its_asks_told(team):
    team.dead, team.due = [7], None
    got = run(team_flow.look(21, LookAtTeam(verdicts=[], news=[])))
    assert team.calls[:3] == ["sweep", ("asks", 21, 7), ("run_due", 21)]
    assert got.did == "gave up on check-in 7" and got.due_at is None


def test_a_look_that_failed_answers_nothing_so_what_came_in_is_kept(team):
    """What is due before the tip has run all the same: Dime's trouble costs nobody their lineup."""
    team.ran = RuntimeError("the database hiccuped")
    with pytest.raises(RuntimeError):
        run(team_flow.look(21, LookAtTeam(verdicts=[], news=[40])))
    assert team.calls[-1] == "before_tip"


@pytest.mark.parametrize("dimes, before_tip, sooner", [(NEXT, NEXT - timedelta(hours=1), NEXT - timedelta(hours=1)),
                                                       (NEXT, NEXT + timedelta(hours=1), NEXT), (None, NEXT, NEXT),
                                                       (NEXT, None, NEXT), (None, None, None)])
def test_the_next_look_is_the_sooner_of_dimes_and_what_is_due_before_the_tip(team, dimes, before_tip, sooner):
    team.due, team.before_tip = dimes, pre_game.Looked(["lineup: applied"], before_tip)
    got = run(team_flow.look(21, LookAtTeam(verdicts=[], news=[])))
    assert got.due_at == sooner and got.did == "lineup: applied"


def test_a_check_in_that_ended_has_its_team_looked_at_once(team):
    run(team_flow.freed(21, 7))
    team.row = SimpleNamespace(paused_at=NOW, next_checkin_at=NEXT)      # just paused: the look clears its time
    run(team_flow.freed(21, 8))
    assert team.sent == [(TEAM_LOOK, 21, "team-look-checkin-7"), (TEAM_LOOK, 21, "team-look-checkin-8")]


@pytest.mark.parametrize("row", [None, SimpleNamespace(paused_at=NOW, next_checkin_at=None), RuntimeError("no database")],
                         ids=["never run by Dime", "paused", "unreadable"])
def test_a_team_dime_never_looks_at_is_not_told_and_nothing_is_raised(team, row):
    team.row = row
    run(team_flow.freed(21, 7))
    assert team.sent == []
