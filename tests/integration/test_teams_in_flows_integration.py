"""
Integration: a look at a team Dime runs (services/steps/team_flow.py) against the real schema: when it is looked at
next, a check-in whose process died given up on, a paused team's time cleared, and the flows service's list of
timers, which holds the same times. No check-in starts here: the server's switch is off, which leaves the times.
"""

import asyncio
import json
from datetime import datetime, time, timedelta, timezone

import pytest

from cv_core.nba_calendar import nba_date_et
from core.settings import settings
from db.base import db
from db.models.autopilot import AiCheckin, Autopilot
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from schemas.flows import LookAtTeam, TakeAsk
from services.steps import flow_timers, team_flow
from services.clients import flows_client
from services.dime import asks, checkins, events

pytestmark = [pytest.mark.integration]


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def schedule(integration_db, monkeypatch):
    """Games every night this week, so the next check-in is a day off at most."""
    db.execute_sql("TRUNCATE usr.autopilot, usr.ai_checkins RESTART IDENTITY CASCADE")
    monkeypatch.setattr(settings, "ai_enabled", False)
    for abbrev in ("SAS", "OKC"):
        NBATeam.get_or_create(id=abbrev, defaults={"name": abbrev, "city": abbrev, "conference": "West",
                                                   "division": "Southwest"})
    for n in range(-1, 7):
        Game.create(game_id=f"00226007{n + 10:02d}", game_date=nba_date_et() + timedelta(days=n), season="2026-27",
                    home_team="SAS", away_team="OKC", start_time_et=time(20))


@pytest.fixture
def me(integration_db, monkeypatch):
    row = User.create(email="teamflow@courtvision.dev", clerk_user_id="user_teamflow", created_at=_now())
    monkeypatch.setattr(settings, "ai_agent_user_ids", [row.user_id])
    return row


def _team(user, name="Minomjep"):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))


def _dime(user, team, *, due=None, paused=False):
    now = _now()
    return Autopilot.create(team_id=team.team_id, user_id=user.user_id, created_at=now, updated_at=now, active_since=now,
                            paused_at=now if paused else None, paused_by="user" if paused else None, next_checkin_at=due)


def _running(user, team, stale_in):
    checkin = run(checkins._claim(team.team_id, user.user_id, "morning", nba_date_et(), _now(), manual=True, now=_now()))
    AiCheckin.update(stale_at=_now() + stale_in).where(AiCheckin.id == checkin).execute()
    return AiCheckin.get_by_id(checkin)


def _look(team):
    return run(team_flow.look(team.team_id, LookAtTeam(verdicts=[], news=[])))


def _timers():
    return {t.key: t.due_at for t in run(flow_timers.timers()).timers if t.object == "Team"}


def test_a_look_answers_when_the_next_check_in_opens(me):
    team = _team(me)
    _dime(me, team, due=_now() - timedelta(minutes=1))          # just switched on, or its time has come
    assert _timers()[str(team.team_id)] < _now()
    got = _look(team)
    assert _now() < got.due_at < _now() + timedelta(days=2)
    assert Autopilot.get(Autopilot.team_id == team.team_id).next_checkin_at == got.due_at
    assert _timers() == {str(team.team_id): got.due_at} and _look(team).due_at == got.due_at


def test_while_a_check_in_runs_the_team_is_looked_at_when_it_would_be_given_up_on(me, monkeypatch):
    # No check-in opens within the hour, whatever the clock says: one that opened first would be the next look
    slots_for = checkins.slots_for
    monkeypatch.setattr(checkins, "slots_for", lambda *day: [
        s for s in slots_for(*day) if not _now() < s.due_at < _now() + timedelta(hours=1)])
    team, resting = _team(me), _team(me, "Asks only")
    _dime(me, team, due=_now() + timedelta(days=1))
    mine = _running(me, team, timedelta(minutes=10))
    # What an ask runs on a team whose check-ins are off is swept by the same look
    other = _running(me, resting, timedelta(minutes=5))
    got = _look(team)
    # The look plans the next regular check-in on the real clock, which can come before the ten minutes are over
    due = min(mine.stale_at, Autopilot.get(Autopilot.team_id == team.team_id).next_checkin_at)
    assert got.due_at == due
    assert _timers() == {str(team.team_id): due, str(resting.team_id): other.stale_at}

    run(checkins._settle(mine.id, "done", None, None, 0, _now()))
    assert _look(team).due_at == Autopilot.get(Autopilot.team_id == team.team_id).next_checkin_at != mine.stale_at


def test_a_check_in_whose_process_died_is_given_up_on_by_the_look_and_its_asks_told(me, monkeypatch):
    team, told = _team(me), []
    dead = _running(me, team, -timedelta(minutes=1))

    async def send(command, key, message, *, idempotency_key):
        told.append((command.object, key, idempotency_key))
        return True
    monkeypatch.setattr(flows_client, "send", send)
    row = run(asks.admit(team.team_id, TakeAsk(ask_id=910_001, user_id=me.user_id, conversation_id=1, what="Start Wemby if he plays",
                                               due_at=_now() - timedelta(minutes=2)), _now()))
    got = _look(team)
    assert got.did == f"gave up on check-in {dead.id}" and got.due_at is None and _timers() == {}
    assert AiCheckin.get_by_id(dead.id).reason == "stale" and row is not None
    assert told == [("Ask", team.team_id, f"ask-look-checkin-{dead.id}")]


def test_what_waited_for_a_check_in_whose_process_died_gets_its_turn_at_the_same_look(me, monkeypatch):
    """Nothing is due on the schedule, and nothing new comes in with the look: what came in while the check-in
    ran is answered all the same."""
    team, now, started = _team(me), _now(), []
    _dime(me, team, due=now + timedelta(hours=1))
    Autopilot.update(ai_rows=["late_scratch"]).where(Autopilot.team_id == team.team_id).execute()
    dead = _running(me, team, -timedelta(minutes=1))
    db.execute_sql("INSERT INTO nba.players (id, name, name_normalized, created_at, updated_at)"
                   " VALUES (1641705, 'Victor Wembanyama', 'victor wembanyama', now(), now()) ON CONFLICT DO NOTHING")
    out = events.Fact(source=events.AVAILABILITY, player_id=1641705, summary="Wemby (ankle) is out", verdict="out",
                      game_date=nba_date_et(), tip_at=now + timedelta(hours=5), changed_at=now)
    assert run(events.record(team.team_id, me.user_id, nba_date_et(), [out], now)) == 1

    async def start_event(row, today, now):
        started.append((row.team_id_id, [e.summary for e in await events.pending(row.team_id_id)]))
        return checkins.Started(99, row.team_id_id, checkins.EVENT, today)

    async def quiet(*args, **kwargs):
        return None
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    monkeypatch.setattr(checkins.Calendar, "slots", lambda self, day=None: [])
    monkeypatch.setattr(checkins, "start_event", start_event)
    monkeypatch.setattr(events, "refresh_roster", quiet)
    monkeypatch.setattr(flows_client, "send", quiet)
    got = _look(team)
    assert got.did == f"gave up on check-in {dead.id}; started a {checkins.EVENT} check-in"
    assert started == [(team.team_id, ["Wemby (ankle) is out"])]


def test_a_team_paused_or_no_longer_its_owner_s_has_no_next_look(me):
    paused, sold = _team(me), _team(me, "Sold")
    other = User.create(email="teamflow2@courtvision.dev", clerk_user_id="user_teamflow2", created_at=_now())
    _dime(me, paused, due=_now(), paused=True)
    _dime(me, sold, due=_now() + timedelta(hours=1))
    Team.update(user_id=other.user_id).where(Team.team_id == sold.team_id).execute()
    assert _timers() == {}
    for team in (paused, sold):
        assert _look(team).due_at is None
        assert Autopilot.get(Autopilot.team_id == team.team_id).next_checkin_at is None


def test_a_check_in_that_ended_has_dime_s_teams_looked_at_and_no_others(me, monkeypatch):
    dimes, rest, told = _team(me), _team(me, "Asks only"), []
    _dime(me, dimes, due=_now())

    async def send(command, key, message, *, idempotency_key):
        told.append((command.object, command.handler, key))
        return True
    monkeypatch.setattr(flows_client, "send", send)
    for team in (dimes, rest):
        run(team_flow.freed(team.team_id, 7))
    assert told == [("Team", "look", dimes.team_id)]
