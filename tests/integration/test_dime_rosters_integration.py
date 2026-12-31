"""
Integration: the stored rosters of Dime's teams (usr.autopilot_rosters, migration 0075; services/dime/rosters.py)
against the real schema: they say whose news and verdicts a team hears. And a team that starts to listen
is looked at at once.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from core.settings import settings
from db.base import db
from db.models.autopilot import Autopilot
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.moves import levels
from services.dime import rosters

pytestmark = [pytest.mark.integration]

WEMBY, CASTLE, FOX = 990031, 990032, 990033          # test players (NBA ids), with ESPN ids below
ESPN = {WEMBY: 5104157, CASTLE: 5105565, FOX: 4066259}


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def players(integration_db):
    db.execute_sql("TRUNCATE usr.autopilot RESTART IDENTITY CASCADE")
    for pid, espn_id in ESPN.items():
        db.execute_sql(
            "INSERT INTO nba.players (id, name, name_normalized, espn_id, created_at, updated_at)"
            " VALUES (%s, %s, %s, %s, now(), now())",
            (pid, f"Test {pid}", f"test {pid}", espn_id))
    yield


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)


@pytest.fixture
def user(integration_db):
    return User.create(email="dime-rosters@courtvision.dev", clerk_user_id="user_dime_rosters", created_at=_now())


def _team(user, name="Minomjep"):
    info = {"provider": "espn", "league_id": 552315826, "team_name": name, "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{name}", league_info=json.dumps(info))


@pytest.fixture
def team(user):
    return _team(user)


def _autopilot(user, team, *, rows=("late_scratch",)):
    now = _now()
    return Autopilot.create(team_id=team.team_id, user_id=user.user_id, created_at=now, updated_at=now,
                            active_since=now - timedelta(days=2), ai_rows=list(rows))


def _roster(team, *players):
    run(rosters.remember(team.team_id, players))


def _stored(team):
    return sorted(r[0] for r in db.execute_sql(
        "SELECT player_id FROM usr.autopilot_rosters WHERE team_id = %s", (team.team_id,)).fetchall())


# ---- the stored rosters ------------------------------------------------------------------------


def test_a_read_replaces_the_roster_and_an_empty_one_changes_nothing(user, team):
    _roster(team, WEMBY, FOX)
    _roster(team, WEMBY, CASTLE)
    assert _stored(team) == [WEMBY, CASTLE]
    _roster(team)
    assert _stored(team) == [WEMBY, CASTLE]


def test_a_read_keeps_a_player_stored_after_it_began(user, team):
    # An add sent while the read was out: the read may predate ESPN taking it, so he stays until a
    # read that began after him
    _roster(team, WEMBY, FOX)
    began = db.execute_sql("SELECT now()").fetchone()[0]
    run(rosters.moved(team.team_id, ESPN[CASTLE], None))
    run(rosters.remember(team.team_id, [WEMBY, FOX], read_since=began))
    assert _stored(team) == [WEMBY, CASTLE, FOX]
    later = db.execute_sql("SELECT clock_timestamp()").fetchone()[0]
    run(rosters.remember(team.team_id, [WEMBY, FOX], read_since=later))
    assert _stored(team) == [WEMBY, FOX]


def test_a_move_follows_a_stored_roster_and_leaves_an_unread_one_alone(user, team):
    other = _team(user, "Finest")
    _roster(team, WEMBY, FOX)
    run(rosters.moved(team.team_id, ESPN[CASTLE], ESPN[FOX]))
    run(rosters.moved(other.team_id, ESPN[CASTLE], None))         # never read: its first read fills it
    assert _stored(team) == [WEMBY, CASTLE] and _stored(other) == []
    run(rosters.moved(team.team_id, None, ESPN[WEMBY]))
    run(rosters.moved(team.team_id, 1, None))                     # an ESPN id with no player: nothing
    assert _stored(team) == [CASTLE]


def test_a_swap_of_the_last_stored_player_stores_the_one_added(user, team):
    # Read before the drop: the roster was stored, so the add is stored too
    _roster(team, WEMBY)
    run(rosters.moved(team.team_id, ESPN[CASTLE], ESPN[WEMBY]))
    assert _stored(team) == [CASTLE]


def test_an_add_already_stored_takes_the_add_s_time(user, team):
    # Fox is still stored though ESPN dropped him (no read since): re-added here while a read is out,
    # that read (begun before the add) can't take him away
    _roster(team, WEMBY, FOX)
    began = db.execute_sql("SELECT now()").fetchone()[0]
    run(rosters.moved(team.team_id, ESPN[FOX], None))
    run(rosters.remember(team.team_id, [WEMBY], read_since=began))
    assert _stored(team) == [WEMBY, FOX]


def test_a_team_s_roster_is_stored_once_it_was_read(user, team):
    assert run(rosters.stored(team.team_id)) is False
    _roster(team, WEMBY)
    assert run(rosters.stored(team.team_id)) is True


def test_a_dropped_roster_is_gone(user, team):
    other = _team(user, "Finest")
    _roster(team, WEMBY)
    _roster(other, CASTLE)
    run(rosters.drop([team.team_id]))
    assert _stored(team) == [] and _stored(other) == [CASTLE]
    run(rosters.drop_all())
    assert _stored(other) == []


def test_a_deleted_team_takes_its_roster_with_it(user, team):
    _roster(team, WEMBY)
    Team.delete().where(Team.team_id == team.team_id).execute()
    assert db.execute_sql("SELECT count(*) FROM usr.autopilot_rosters").fetchone()[0] == 0


# ---- starting to listen ------------------------------------------------------------------------


def _next_look(team):
    return Autopilot.get(Autopilot.team_id == team.team_id).next_checkin_at


def test_a_team_that_starts_to_listen_is_looked_at_at_once(user, team, on):
    _autopilot(user, team, rows=())
    later = _now() + timedelta(hours=3)
    Autopilot.update(next_checkin_at=later).where(Autopilot.team_id == team.team_id).execute()
    before = _now()
    run(levels.apply(team.team_id, user.user_id, levels.Change(levels={"late_scratch": "ai"}), _now()))
    assert before <= _next_look(team) <= _now()


def test_a_team_already_listening_keeps_its_next_look(user, team, on):
    _autopilot(user, team)
    later = _now() + timedelta(hours=3)
    Autopilot.update(next_checkin_at=later).where(Autopilot.team_id == team.team_id).execute()
    run(levels.apply(team.team_id, user.user_id, levels.Change(levels={"lineup": "ai"}), _now()))
    assert _next_look(team) == later
