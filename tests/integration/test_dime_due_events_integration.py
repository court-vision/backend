"""
Integration: migration 0070 (Dime's asks and check-ins on due events, the trigger runner's step 4b)
against the real schema.

A waiting ask holds its time on the bus (ask.due), a switched-on team its next look (checkin.due, from
usr.autopilot.next_checkin_at), a running check-in its stale time (checkin.stale); each write replaces
the row's unhandled event and a row that stops being due drops it. A check-in leaving `running` puts
what waited on it back on the bus: the team's due asks, and the look written as its stale time. The
runs take only what the events name and put back what is not due yet. Plus the backfill and the
rollback.
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.settings import settings
from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.autopilot import AiAsk, AiCheckin, Autopilot
from db.models.teams import Team
from db.models.users import User
from services.ai import asks, checkins, levels

pytestmark = [pytest.mark.integration]

DAY = date(2026, 12, 13)
FORWARD = (Path(MIGRATIONS_DIR) / "0070__dime_due_events.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0070__dime_due_events.rollback.sql").read_text()


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def no_events(integration_db):
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    db.execute_sql("TRUNCATE usr.ai_asks, usr.ai_checkins, usr.autopilot RESTART IDENTITY CASCADE")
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


def _ask(user, team, due_at, state="pending"):
    now = _now()
    return AiAsk.create(user_id=user.user_id, team_id=team.team_id, what="Start Wemby if he's cleared",
                        due_at=due_at, state=state, created_at=now, updated_at=now)


def _autopilot(user, team, *, paused=False, next_at=None):
    now = _now()
    return Autopilot.create(team_id=team.team_id, user_id=user.user_id, created_at=now, updated_at=now,
                            active_since=now - timedelta(days=2), paused_at=now if paused else None,
                            next_checkin_at=next_at)


def _claim(user, team, *, kind="morning", manual=False, started=None):
    return run(checkins._claim(team.team_id, user.user_id, kind, DAY, _now(), manual=manual,
                               now=started or _now()))


def _events(kind):
    """(id, keys, due_at) of the unhandled due events of `kind`, oldest first."""
    rows = db.execute_sql(
        "SELECT e.id, e.keys, e.due_at FROM ops.events e WHERE e.due_at IS NOT NULL AND e.kind = %s "
        "AND NOT EXISTS (SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id) ORDER BY e.id", (kind,))
    return [(i, k if isinstance(k, dict) else json.loads(k), d) for i, k, d in rows.fetchall()]


def _due(kind, key):
    """{row id: due_at} of the unhandled due events of `kind` (one per row)."""
    out = {}
    for _id, keys, due_at in _events(kind):
        (row_id,) = keys[key]
        assert row_id not in out, "one unhandled due event per row"
        out[row_id] = due_at
    return out


def _handle(event_id, job):
    db.execute_sql("INSERT INTO ops.events_handled (event_id, job) VALUES (%s, %s)", (event_id, job))


def _stale_at(checkin_id):
    return AiCheckin.get_by_id(checkin_id).stale_at


# ---- asks -------------------------------------------------------------------------------------


def test_a_waiting_ask_is_due_at_its_time_until_it_starts_or_closes(user, team):
    at = _now() + timedelta(hours=2)
    a, b = _ask(user, team, at), _ask(user, team, at + timedelta(minutes=5))
    assert _due("ask.due", "asks") == {a.id: at, b.id: at + timedelta(minutes=5)}
    # Cancelled, or taken by the check-in that runs it: due no more
    run(asks._close(a.id, asks.CANCELLED, "user", _now()))
    checkin_id = _claim(user, team, kind="ask", manual=True)
    assert run(asks.take(b.id, checkin_id, _now())) is True
    assert _due("ask.due", "asks") == {}


def test_a_named_ask_not_due_yet_goes_back_on_the_bus(user, team, on):
    at = _now() + timedelta(minutes=10)
    row = _ask(user, team, at)
    ((event_id, _, _),) = _events("ask.due")
    out = run(asks.run_due(_now(), ask_ids=[row.id]))
    assert out["requeued"] == 1 and out["started"] == []
    (fresh,) = _events("ask.due")
    assert fresh[0] != event_id and fresh[2] == at                    # a new event, at its time


def test_off_on_the_server_a_named_due_ask_is_skipped(user, team, monkeypatch):
    monkeypatch.setattr(settings, "ai_enabled", False)
    row = _ask(user, team, _now() - timedelta(seconds=5))
    out = run(asks.run_due(_now(), ask_ids=[row.id]))
    fresh = AiAsk.get_by_id(row.id)
    assert out["closed"] == 1 and (fresh.state, fresh.reason) == (asks.SKIPPED, asks.OFF)
    assert _due("ask.due", "asks") == {}


# ---- check-ins: the stale time ----------------------------------------------------------------


def test_a_running_check_in_is_due_to_be_swept_at_its_stale_time_until_it_settles(user, team, monkeypatch):
    monkeypatch.setattr(settings, "autopilot_checkin_timeout_seconds", 360.0)
    started = _now()
    checkin_id = _claim(user, team, started=started)
    assert _due("checkin.stale", "checkins") == {checkin_id: started + timedelta(minutes=16)}
    run(checkins._settle(checkin_id, "done", None, None, 0, _now()))
    assert _due("checkin.stale", "checkins") == {}
    # A missed or skipped one never runs, so it has no stale time
    run(checkins._claim(team.team_id, user.user_id, "pre_lock", DAY, _now(), manual=False, now=_now(),
                        state="missed", reason="window_closed"))
    assert _due("checkin.stale", "checkins") == {}


def test_a_named_stale_check_in_is_failed_and_one_not_stale_yet_goes_back(user, team, on):
    dead = _claim(user, team, started=_now() - timedelta(minutes=20))
    AiCheckin.update(stale_at=_now() - timedelta(minutes=4)).where(AiCheckin.id == dead).execute()
    out = run(checkins.run_due(_now(), team_ids=[], checkin_ids=[dead]))
    assert out["stale"] == 1 and AiCheckin.get_by_id(dead).state == "failed"
    alive = _claim(user, team, kind="pre_lock")
    ((event_id, _, _),) = _events("checkin.stale")
    out = run(checkins.run_due(_now(), team_ids=[], checkin_ids=[alive]))
    assert out["stale"] == 0 and out["requeued"] == 1 and AiCheckin.get_by_id(alive).state == "running"
    (fresh,) = _events("checkin.stale")
    assert fresh[0] != event_id and fresh[2] == _stale_at(alive)


# ---- check-ins: the team's next look ----------------------------------------------------------


def test_a_switched_on_team_is_due_at_its_next_look_and_a_paused_one_is_not(user, team):
    at = _now() + timedelta(hours=3)
    _autopilot(user, team, next_at=at)
    assert _due("checkin.due", "teams") == {team.team_id: at}
    Autopilot.update(paused_at=_now()).where(Autopilot.team_id == team.team_id).execute()
    assert _due("checkin.due", "teams") == {}
    Autopilot.update(paused_at=None).where(Autopilot.team_id == team.team_id).execute()
    assert _due("checkin.due", "teams") == {team.team_id: at}
    Autopilot.update(next_checkin_at=None).where(Autopilot.team_id == team.team_id).execute()
    assert _due("checkin.due", "teams") == {}
    # Another column written: the event is left as it is
    Autopilot.update(next_checkin_at=at).where(Autopilot.team_id == team.team_id).execute()
    (before,) = _events("checkin.due")
    Autopilot.update(ai_rows=["lineup"]).where(Autopilot.team_id == team.team_id).execute()
    assert _events("checkin.due") == [before]


def test_switching_check_ins_on_looks_at_the_team_at_once(user, team):
    _autopilot(user, team, paused=True, next_at=_now() + timedelta(hours=3))
    assert _due("checkin.due", "teams") == {}
    before = _now()
    run(levels.apply(team.team_id, user.user_id, levels.Change(checkins=True), _now()))
    (due_at,) = _due("checkin.due", "teams").values()
    assert before <= due_at <= _now()


def test_a_look_waiting_on_a_running_check_in_comes_when_it_ends(user, team):
    checkin_id = _claim(user, team)
    stale_at = _stale_at(checkin_id)
    _autopilot(user, team)
    run(checkins._set_next(team.team_id, stale_at, checkin_id))
    assert _due("checkin.due", "teams") == {team.team_id: stale_at}
    run(checkins._settle(checkin_id, "done", None, None, 0, _now()))
    (due_at,) = _due("checkin.due", "teams").values()
    assert due_at <= _now()                                            # now, not at the stale time


def test_a_look_not_waiting_on_the_check_in_is_left_when_it_ends(user, team):
    checkin_id = _claim(user, team)
    later = _now() + timedelta(hours=5)
    _autopilot(user, team, next_at=later)
    run(checkins._settle(checkin_id, "done", None, None, 0, _now()))
    assert _due("checkin.due", "teams") == {team.team_id: later}


def test_a_look_written_after_the_check_in_it_waits_on_ended_is_now(user, team):
    checkin_id = _claim(user, team)
    stale_at = _stale_at(checkin_id)
    run(checkins._settle(checkin_id, "done", None, None, 0, _now()))
    _autopilot(user, team)
    run(checkins._set_next(team.team_id, stale_at, checkin_id))
    (due_at,) = _due("checkin.due", "teams").values()
    assert due_at <= _now()


def test_a_running_check_in_ending_puts_the_team_s_due_asks_back(user, team):
    waiting = _ask(user, team, _now() - timedelta(minutes=3))
    later = _ask(user, team, _now() + timedelta(hours=1))
    for event_id, _, _ in _events("ask.due"):
        _handle(event_id, "dime-asks")                                 # the call that found the team busy
    checkin_id = _claim(user, team)
    run(checkins._settle(checkin_id, "failed", "AI_TIMEOUT", None, 0, _now()))
    assert _due("ask.due", "asks") == {waiting.id: waiting.due_at}
    assert later.id not in _due("ask.due", "asks")


def test_a_check_in_dropped_before_its_turn_frees_the_team_and_a_late_settle_does_not_again(user, team):
    waiting = _ask(user, team, _now() - timedelta(minutes=3))
    for event_id, _, _ in _events("ask.due"):
        _handle(event_id, "dime-asks")
    checkin_id = _claim(user, team, kind="ask", manual=True)
    run(checkins._drop(checkin_id))
    assert _due("ask.due", "asks") == {waiting.id: waiting.due_at}
    assert _due("checkin.stale", "checkins") == {}
    # A check-in the sweep failed that finishes after all: failed -> done is no second freeing
    for event_id, _, _ in _events("ask.due"):
        _handle(event_id, "dime-asks")
    other = _claim(user, team)
    run(checkins._sweep(_now(), _now() + timedelta(hours=1)))
    for event_id, _, _ in _events("ask.due"):
        _handle(event_id, "dime-asks")
    run(checkins._settle(other, "done", None, None, 0, _now()))
    assert _due("ask.due", "asks") == {}


def test_the_teams_of_named_check_ins_no_longer_running(user, team):
    running = _claim(user, team)
    assert run(checkins._teams_done([running])) == []
    run(checkins._sweep(_now(), _now() + timedelta(hours=1)))       # its process died
    assert run(checkins._teams_done([running, running + 1000])) == [team.team_id]


def test_a_team_no_longer_run_loses_its_look_unless_it_was_resumed_meanwhile(user, team):
    now = _now()
    _autopilot(user, team, next_at=now + timedelta(hours=1))
    Autopilot.update(paused_at=now).where(Autopilot.team_id == team.team_id).execute()
    run(checkins._clear_next(team.team_id, barred=False))
    assert Autopilot.get_by_id(team.team_id).next_checkin_at is None
    # Resumed after the run read it paused: the resume's look (now) stands
    Autopilot.update(paused_at=None, next_checkin_at=now).where(Autopilot.team_id == team.team_id).execute()
    run(checkins._clear_next(team.team_id, barred=False))
    assert Autopilot.get_by_id(team.team_id).next_checkin_at == now
    assert _due("checkin.due", "teams") == {team.team_id: now}
    run(checkins._clear_next(team.team_id, barred=True))           # its account lost CV AI
    assert Autopilot.get_by_id(team.team_id).next_checkin_at is None


def test_a_named_look_writes_the_team_s_next_one(user, team, on, monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_user_ids", [user.user_id])
    now = _now()
    _autopilot(user, team, next_at=now)
    Autopilot.update(active_since=now).where(Autopilot.team_id == team.team_id).execute()
    run(checkins.run_due(now, team_ids=[team.team_id]))
    row = Autopilot.get_by_id(team.team_id)
    cal = run(checkins.calendar(now, checkins.LOOK_DAYS))
    expected, _ = checkins.next_look(cal.upcoming(now), set(), now, now, None)
    if expected is None:
        expected = run(checkins._Later(cal.today).at())
    assert row.next_checkin_at == expected
    assert _due("checkin.due", "teams") == ({team.team_id: expected} if expected is not None else {})


def test_a_named_team_no_longer_run_gets_no_next_look(user, team, on, monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_user_ids", [])
    _autopilot(user, team, next_at=_now())
    run(checkins.run_due(_now(), team_ids=[team.team_id]))
    assert Autopilot.get_by_id(team.team_id).next_checkin_at is None
    assert _due("checkin.due", "teams") == {}


# ---- the migration ---------------------------------------------------------------------------


def test_the_backfill_records_what_is_waiting_running_and_switched_on_once(user, team):
    ask = _ask(user, team, _now() + timedelta(hours=1))
    _ask(user, team, _now() - timedelta(hours=1), state="cancelled")
    started = _now() - timedelta(minutes=2)
    checkin_id = _claim(user, team, started=started)
    AiCheckin.update(stale_at=None).where(AiCheckin.id == checkin_id).execute()
    _autopilot(user, team)
    db.execute_sql(FORWARD)                                            # as on the day it is applied
    assert _due("ask.due", "asks") == {ask.id: ask.due_at}
    assert _due("checkin.stale", "checkins") == {checkin_id: started + timedelta(minutes=16)}
    (due_at,) = _due("checkin.due", "teams").values()
    assert due_at <= _now()                                            # looked at once, now


def test_0070_rollback_and_forward(user, team):
    ask = _ask(user, team, _now() + timedelta(hours=1))
    db.execute_sql(ROLLBACK)
    cols = {r[0] for r in db.execute_sql(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'usr' "
        "AND table_name IN ('autopilot', 'ai_checkins')")}
    assert not cols & {"next_checkin_at", "stale_at"}
    assert db.execute_sql("SELECT count(*) FROM ops.events WHERE kind = 'ask.due'").fetchone()[0] == 0
    events = db.execute_sql("SELECT count(*) FROM ops.events").fetchone()[0]
    AiAsk.update(due_at=AiAsk.due_at).where(AiAsk.id == ask.id).execute()          # no trigger left
    assert db.execute_sql("SELECT count(*) FROM ops.events").fetchone()[0] == events
    db.execute_sql(FORWARD)
    assert _due("ask.due", "asks") == {ask.id: ask.due_at}
