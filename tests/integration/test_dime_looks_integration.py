"""
Integration: when Dime's teams are next looked at and when a running check-in counts as dead
(usr.autopilot.next_checkin_at and usr.ai_checkins.stale_at, migration 0070; services/dime/checkins.py)
against the real schema.

A look on the schedule writes the team's next one, switching check-ins on or starting to listen makes it
now, and a team no longer run has none. tests/integration/test_teams_in_flows_integration.py has the look
as the Team object's step.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from core.settings import settings
from db.base import db
from db.models.autopilot import AiCheckin, Autopilot
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.dime import checkins
from services.moves import levels

pytestmark = [pytest.mark.integration]

DAY = date(2026, 12, 13)


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def no_teams(integration_db):
    db.execute_sql("TRUNCATE usr.ai_checkins, usr.autopilot RESTART IDENTITY CASCADE")
    yield


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)


@pytest.fixture
def user(integration_db):
    return User.create(email="dime-due@courtvision.dev", clerk_user_id="user_dime_due", created_at=_now())


@pytest.fixture
def team(user):
    info = {"provider": "espn", "league_id": 552315826, "team_name": "Minomjep", "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier="552315826Minomjep", league_info=json.dumps(info))


def _autopilot(user, team, *, paused=False, next_at=None, since=None):
    now = _now()
    return Autopilot.create(team_id=team.team_id, user_id=user.user_id, created_at=now, updated_at=now,
                            active_since=since or now - timedelta(days=2), paused_at=now if paused else None,
                            next_checkin_at=next_at)


def _claim(user, team, *, kind="morning", manual=False, started=None, **kw):
    return run(checkins._claim(team.team_id, user.user_id, kind, DAY, _now(), manual=manual,
                               now=started or _now(), **kw))


def _stale_at(checkin_id):
    return AiCheckin.get_by_id(checkin_id).stale_at


def _next(team):
    return Autopilot.get_by_id(team.team_id).next_checkin_at


# ---- the stale time -----------------------------------------------------------------------------


def test_a_running_check_in_holds_the_time_it_counts_as_dead_and_a_missed_one_has_none(user, team, monkeypatch):
    monkeypatch.setattr(settings, "autopilot_checkin_timeout_seconds", 360.0)
    started = _now()
    assert _stale_at(_claim(user, team, started=started)) == started + timedelta(minutes=16)
    assert _stale_at(_claim(user, team, kind="pre_lock", state="missed", reason="window_closed")) is None


def test_a_check_in_dropped_before_its_turn_leaves_no_row(user, team):
    checkin_id = _claim(user, team, kind="ask", manual=True)
    run(checkins._drop(checkin_id))
    assert AiCheckin.get_or_none(AiCheckin.id == checkin_id) is None


# ---- the team's next look -----------------------------------------------------------------------


def test_switching_check_ins_on_looks_at_the_team_at_once(user, team):
    _autopilot(user, team, paused=True, next_at=_now() + timedelta(hours=3))
    before = _now()
    run(levels.apply(team.team_id, user.user_id, levels.Change(checkins=True), _now()))
    assert before <= _next(team) <= _now()


def test_a_look_that_waits_on_a_check_in_is_at_its_stale_time_while_it_runs_and_now_once_it_ended(user, team):
    checkin_id = _claim(user, team)
    stale_at = _stale_at(checkin_id)
    _autopilot(user, team)
    run(checkins._set_next(team.team_id, stale_at, checkin_id))
    assert _next(team) == stale_at
    # It ended after the look read it running and before the look wrote its next one
    run(checkins._settle(checkin_id, "done", None, None, 0, _now()))
    run(checkins._set_next(team.team_id, stale_at, checkin_id))
    assert _next(team) <= _now()


def test_a_check_in_that_ends_leaves_a_look_that_does_not_wait_on_it(user, team):
    checkin_id = _claim(user, team)
    later = _now() + timedelta(hours=5)
    _autopilot(user, team, next_at=later)
    run(checkins._settle(checkin_id, "done", None, None, 0, _now()))
    assert _next(team) == later


def test_a_team_no_longer_run_loses_its_look_unless_it_was_resumed_meanwhile(user, team):
    now = _now()
    _autopilot(user, team, next_at=now + timedelta(hours=1), paused=True)
    run(checkins._clear_next(team.team_id, barred=False))
    assert _next(team) is None
    # Resumed after the look read it paused: the resume's look (now) stands
    Autopilot.update(paused_at=None, next_checkin_at=now).where(Autopilot.team_id == team.team_id).execute()
    run(checkins._clear_next(team.team_id, barred=False))
    assert _next(team) == now
    run(checkins._clear_next(team.team_id, barred=True))           # its account lost CV AI
    assert _next(team) is None


def test_a_look_writes_the_team_s_next_one(user, team, on, monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_user_ids", [user.user_id])
    now = _now()
    _autopilot(user, team, next_at=now, since=now)
    run(checkins.run_due(team.team_id, now))
    cal = run(checkins.calendar(now, checkins.LOOK_DAYS))
    expected, _ = checkins.next_look(cal.upcoming(now), set(), now, now, None)
    assert _next(team) == (expected or run(checkins._past_the_look_ahead(cal.today)))


def test_a_team_without_access_gets_no_next_look(user, team, on, monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_user_ids", [])
    _autopilot(user, team, next_at=_now())
    run(checkins.run_due(team.team_id))
    assert _next(team) is None
