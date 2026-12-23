"""
Integration: migration 0075 (the indirect-triggers sweep's third chunk) against the real schema.

Dime's events are recorded only for players on the stored roster of a team that listens
(usr.autopilot_rosters; ops.dime_hears): dime.news from a news item's player links (the kinds and
freshness services/ai/events.py reads), dime.verdicts from a verdict.reaction's changes. news.stored
is gone. The rosters follow services/ai/rosters.py's writes; a team that starts to listen is looked
at at once. The migration's seeds, and its rollback.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.settings import settings
from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.autopilot import Autopilot
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.ai import levels, rosters

pytestmark = [pytest.mark.integration]

FORWARD = (Path(MIGRATIONS_DIR) / "0075__events_only_when_due.sql").read_text()
ROLLBACK = (Path(MIGRATIONS_DIR) / "0075__events_only_when_due.rollback.sql").read_text()

WEMBY, CASTLE, FOX = 990031, 990032, 990033          # test players (NBA ids), with ESPN ids below
ESPN = {WEMBY: 5104157, CASTLE: 5105565, FOX: 4066259}


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def schema(integration_db):
    # Other files roll migrations back and forward again: this one's objects as 0075 leaves them
    db.execute_sql(FORWARD)
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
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


def _autopilot(user, team, *, rows=("late_scratch",), switch=False, paused=False):
    now = _now()
    return Autopilot.create(team_id=team.team_id, user_id=user.user_id, created_at=now, updated_at=now,
                            active_since=now - timedelta(days=2), paused_at=now if paused else None,
                            paused_by="user" if paused else None, ai_rows=list(rows), autopilot=switch)


def _roster(team, *players):
    run(rosters.remember(team.team_id, players))


def _stored(team):
    return sorted(r[0] for r in db.execute_sql(
        "SELECT player_id FROM usr.autopilot_rosters WHERE team_id = %s", (team.team_id,)).fetchall())


def _events(kind=None):
    """The events recorded, oldest first; due events (a new team's pre_game.due, a look's checkin.due)
    left out."""
    rows = db.execute_sql("SELECT kind, keys FROM ops.events WHERE due_at IS NULL ORDER BY id").fetchall()
    out = [(k, v if isinstance(v, dict) else json.loads(v)) for k, v in rows]
    return [(k, v) for k, v in out if kind is None or k == kind]


_ITEM = [0]


def _news(*players, kind="injury", published=timedelta(minutes=10)):
    """The news feed's write: the item, then its player links in the next statement, one transaction."""
    _ITEM[0] += 1
    with db.atomic():
        item_id = db.execute_sql(
            "INSERT INTO nba.news_items (source, source_item_id, headline, kind, published_at)"
            " VALUES ('test_feed', %s, 'Wemby (ankle) questionable', %s, %s) RETURNING id",
            (f"i{_ITEM[0]}", kind, _now() - published if published is not None else None)).fetchone()[0]
        if players:
            db.execute_sql(
                "INSERT INTO nba.news_item_players (news_item_id, player_id, linked_by)"
                " SELECT %s, p, 'espn_id' FROM unnest(%s::integer[]) AS p", (item_id, list(players)))
    return item_id


def _change(pid, verdict="out", at="2026-12-18T23:10:00+00:00"):
    return {"player_id": pid, "game_date": "2026-12-18", "verdict": verdict, "previous_verdict": "available",
            "reason": "Left Ankle; Sprain", "source": "nba_report", "changed_at": at}


def _reaction(*changes):
    keys = {"players": sorted({c["player_id"] for c in changes if isinstance(c, dict)
                               and isinstance(c.get("player_id"), int)}),
            "dates": ["2026-12-18"], "changes": list(changes)}
    with db.atomic():
        db.execute_sql("SELECT ops.emit_event('verdict.reaction', %s::jsonb)", (json.dumps(keys),))


# ---- dime.news ---------------------------------------------------------------------------------


def test_news_about_a_player_a_listening_team_rosters_is_dime_s(user, team):
    _autopilot(user, team)
    _roster(team, WEMBY, CASTLE)
    a = _news(WEMBY, FOX)
    assert _events() == [("dime.news", {"items": [a]})]


def test_news_dime_does_not_read_records_nothing(user, team):
    _autopilot(user, team)
    _roster(team, WEMBY)
    _news(FOX)                                                    # on no roster Dime reads
    _news(WEMBY, kind="performance")                              # a box score recap
    _news(WEMBY, published=timedelta(hours=4))                    # a backlog item, not news
    _news(WEMBY, published=None)                                  # no time to tell
    _news()                                                       # linked to no player
    assert _events() == []
    b = _news(WEMBY, kind="transaction")
    assert _events() == [("dime.news", {"items": [b]})]


@pytest.mark.parametrize("setup", ["paused", "below_ai", "other_owner", "no_row"])
def test_a_team_that_does_not_listen_hears_nothing(user, team, setup):
    if setup == "paused":
        _autopilot(user, team, paused=True)
    elif setup == "below_ai":
        _autopilot(user, team, rows=("lineup",))
    elif setup == "other_owner":
        _autopilot(user, team)
        other = User.create(email="other@courtvision.dev", clerk_user_id="user_other", created_at=_now())
        Team.update(user_id=other.user_id).where(Team.team_id == team.team_id).execute()
    _roster(team, WEMBY)
    _news(WEMBY)
    _reaction(_change(WEMBY))
    assert [k for k, _ in _events()] == ["verdict.reaction"]


def test_the_autopilot_switch_listens_whatever_its_rows(user, team):
    _autopilot(user, team, rows=(), switch=True)
    _roster(team, WEMBY)
    a = _news(WEMBY)
    assert _events() == [("dime.news", {"items": [a]})]


# ---- dime.verdicts -----------------------------------------------------------------------------


def test_a_verdict_reaction_is_dime_s_for_the_changes_about_players_it_hears(user, team):
    _autopilot(user, team)
    _roster(team, WEMBY, CASTLE)
    first, second = _change(CASTLE, at="2026-12-18T23:05:00+00:00"), _change(WEMBY, verdict="doubtful")
    # Ids that aren't small whole numbers are no one's, and never break the cast
    _reaction(first, _change(FOX), "not a change", {"player_id": "x"}, {"player_id": "99999999999"},
              {"player_id": [WEMBY]}, second)
    reaction, dime = _events()
    assert reaction[0] == "verdict.reaction"
    assert dime == ("dime.verdicts", {"players": [WEMBY, CASTLE], "changes": [first, second]})


def test_a_reaction_about_no_one_dime_hears_is_only_the_reaction(user, team):
    _autopilot(user, team)
    _roster(team, WEMBY)
    _reaction(_change(FOX))
    with db.atomic():
        db.execute_sql("SELECT ops.emit_event('verdict.changed', %s::jsonb)",
                       (json.dumps({"changes": [_change(WEMBY)]}),))
    assert [k for k, _ in _events()] == ["verdict.reaction", "verdict.changed"]


def test_a_failing_dime_check_never_aborts_the_write_it_follows(user, team):
    """Dime's events are a side effect: an error in either trigger is a warning, and the news feed's
    links and the availability run's verdict.reaction land without them."""
    _autopilot(user, team)
    _roster(team, WEMBY)
    try:
        db.execute_sql("CREATE OR REPLACE FUNCTION ops.dime_hears(p_player integer) RETURNS boolean"
                       " LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'broken on purpose'; END; $$")
        item = _news(WEMBY)
        _reaction(_change(WEMBY))
        assert db.execute_sql("SELECT count(*) FROM nba.news_item_players WHERE news_item_id = %s",
                              (item,)).fetchone()[0] == 1
        assert [k for k, _ in _events()] == ["verdict.reaction"]
    finally:
        db.execute_sql(FORWARD)


def test_news_stored_is_gone(user, team):
    _autopilot(user, team)
    _news()
    assert _events() == []
    assert db.execute_sql("SELECT to_regprocedure('ops.news_items_stored()')").fetchone()[0] is None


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


def test_only_the_triggers_ask_whether_dime_hears_a_player(user, team):
    assert db.execute_sql(
        "SELECT has_function_privilege('public', 'ops.dime_hears(integer)', 'EXECUTE')").fetchone()[0] is False
    assert run(rosters.stored(team.team_id)) is False
    _roster(team, WEMBY)
    assert run(rosters.stored(team.team_id)) is True


def test_dropped_rosters_hear_nothing(user, team):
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


# ---- the migration -----------------------------------------------------------------------------


def test_the_migration_looks_at_each_listening_team_and_sets_the_calendar_jobs_due(user, team):
    other = _team(user, "Finest")
    _autopilot(user, team)
    _autopilot(user, other, rows=("lineup",))
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    before = _now()
    db.execute_sql(FORWARD)
    assert before <= _next_look(team) <= _now() and _next_look(other) is None
    due = {k: d for k, d in db.execute_sql(
        "SELECT kind, due_at FROM ops.events WHERE kind IN ('preseason_market.due', 'playoffs.due')").fetchall()}
    assert set(due) == {"preseason_market.due", "playoffs.due"}
    assert all(before <= d <= _now() for d in due.values())
    # Run again (a redeploy re-reads nothing, but the file is safe twice): one unhandled due event each
    db.execute_sql(FORWARD)
    assert db.execute_sql(
        "SELECT count(*) FROM ops.events e WHERE kind = 'playoffs.due'"
        " AND NOT EXISTS (SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id)").fetchone()[0] == 1


def test_0075_rollback_and_forward(user, team):
    _autopilot(user, team)
    _roster(team, WEMBY)
    try:
        db.execute_sql(ROLLBACK)
        assert db.execute_sql("SELECT to_regclass('usr.autopilot_rosters')").fetchone()[0] is None
        db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
        a = _news(WEMBY)
        _reaction(_change(WEMBY))
        assert [k for k, _ in _events()] == ["news.stored", "verdict.reaction"]
        assert _events("news.stored") == [("news.stored", {"items": [a]})]
    finally:
        db.execute_sql(FORWARD)
    db.execute_sql("TRUNCATE ops.events RESTART IDENTITY CASCADE")
    _roster(team, WEMBY)
    b = _news(WEMBY)
    assert _events() == [("dime.news", {"items": [b]})]
