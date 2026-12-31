"""
Integration: what is done on a team before the first tip (services/moves/pre_game.py) against the real schema: whose teams have
something due and when, the day's row, what is told after a process died, and the check of the night before. The board, the
writer and the notification service are stubs; the way from an outcome to its alert is in tests/unit/test_pre_game.py.
"""

import asyncio
import json
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from cv_core.db.models.guests import Guest
from cv_core.db.models.nba.games import Game
from cv_core.db.models.nba.players import Player
from cv_core.db.models.nba.teams import NBATeam
from cv_core.db.models.notifications import NotificationLog, NotificationPreference, NotificationTeamPreference
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from cv_core.nba_calendar import EASTERN
from cv_core.notifications import NotificationResult
from db.base import db
from db.models.autopilot import Autopilot
from db.models.roster_moves import RosterMove
from schemas.common import ApiStatus
from schemas.daily_actions import DailyActionsRunData, DailyActionsRunResp
from schemas.flows import CameIn, LookAtTeam, VerdictKey
from schemas.lineup_editor import LineupEvaluationData, LineupEvaluationResp, LineupMoveResult
from core.settings import settings
from services.steps import facts_flow, flow_timers, team_flow
from services.moves import lineup_editor_service, pre_game
from services.leagues.write_readback import MAY_BE_MADE

pytestmark = [pytest.mark.integration]

DAY, NEXT = date(2026, 12, 30), date(2027, 1, 1)
WEMBY, WEMBY_ESPN, IDLE_ESPN = 1641705, 5104157, 900
MOVE = LineupMoveResult(player_id=WEMBY_ESPN, name="Victor Wembanyama", from_slot_id=12, from_slot="BE", to_slot_id=11,
                        to_slot="UT", role="start")


def run(coro):
    return asyncio.run(coro)


def et(day, hh, mm=0):
    return EASTERN.localize(datetime(day.year, day.month, day.day, hh, mm)).astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def nights(integration_db):
    """Tips at 7:00 PM on Dec 30 (and a later one) and at 7:30 PM on Jan 1; none on Dec 31."""
    db.execute_sql("TRUNCATE usr.notification_preferences, usr.notification_team_preferences, usr.notification_log,"
                   " usr.autopilot RESTART IDENTITY CASCADE")
    for abbrev in ("SAS", "OKC", "LAL", "BOS"):
        NBATeam.get_or_create(id=abbrev, defaults={"name": abbrev, "city": abbrev, "conference": "West",
                                                   "division": "Southwest"})
    for n, (day, at, home, away) in enumerate([(DAY, time(21, 30), "LAL", "BOS"), (DAY, time(19), "SAS", "OKC"),
                                               (NEXT, time(19, 30), "SAS", "OKC")]):
        Game.create(game_id=f"002260080{n}", game_date=day, season="2026-27", home_team=home, away_team=away, start_time_et=at)
    Player.create(id=WEMBY, espn_id=WEMBY_ESPN, name="Victor Wembanyama", name_normalized="victor wembanyama")


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(at=et(DAY, 12))
    monkeypatch.setattr(pre_game, "_now", lambda: now.at)
    monkeypatch.setattr(team_flow, "_now", lambda: now.at)
    return now


def _user(n, **prefs):
    user = User.create(email=f"pregame{n}@courtvision.dev", clerk_user_id=f"user_pregame_{n}", created_at=datetime(2026, 10, 1))
    if prefs:
        NotificationPreference.create(user=user.user_id, **prefs)
    return user


def _team(user, name="Minomjep", provider="espn", **more):
    info = {"provider": provider, "league_id": 552315826, "team_name": name, "year": 2027, **more}
    return Team.create(user_id=user.user_id, team_identifier=f"552315826{user.user_id}{name}", league_info=json.dumps(info))


def _own(user, team, **fields):
    return NotificationTeamPreference.create(user=user.user_id, team_id=team.team_id, **fields)


def _row(team, log_type="lineup_alert", day=DAY):
    return NotificationLog.get_or_none(NotificationLog.team_id == team.team_id, NotificationLog.notification_type == log_type,
                                       NotificationLog.notification_date == day)


def _took(user, team, source, status="applied", kind="lineup", moves=None, error=None):
    return RosterMove.create(user=user.user_id, team=team.team_id, nba_date=DAY, scoring_period_id=71, kind=kind, source=source,
                             status=status, error=error, moves=moves or [{"player_id": WEMBY_ESPN, "from_slot_id": 12, "to_slot_id": 11}],
                             idempotency_key=f"k{datetime.now().timestamp()}")


@pytest.fixture
def sends(monkeypatch):
    """What is answered for the lineup and for daily actions, and every alert that went out."""
    s = SimpleNamespace(asked=[], alerts=[], lineup=LineupEvaluationData(outcome="planned", moves=[MOVE]),
                        actions=DailyActionsRunData(outcome="noop"), told=NotificationResult(True))

    async def evaluate(req):
        s.asked.append(("lineup", req.team_id, req.apply))
        return LineupEvaluationResp(status=ApiStatus.SUCCESS, message="", data=s.lineup)

    async def actions(req):
        s.asked.append(("daily_actions", req.team_id))
        return DailyActionsRunResp(status=ApiStatus.SUCCESS, message="", data=s.actions)

    async def alert(user_id, key, about):
        s.alerts.append((user_id, key, about))
        return s.told
    monkeypatch.setattr(pre_game.LineupEditorService, "evaluate", staticmethod(evaluate))
    monkeypatch.setattr(pre_game.DailyActionsJob, "run", staticmethod(actions))
    monkeypatch.setattr(pre_game.notifier_client, "alert", alert)
    return s


# ------------------------------- whose, and when ------------------------------- #


def test_the_teams_with_something_on_and_when_each_is_due_next(clock):
    alerts, act, none = _user(1, lineup_alerts_enabled=True, alert_minutes_before=60), _user(
        2, lineup_alerts_enabled=False, daily_actions_level="act"), _user(3)
    mine, mine_too, theirs, saved_nothing = _team(alerts), _team(alerts, "Own minutes"), _team(act), _team(none)
    _own(alerts, mine_too, alert_minutes_before=120, daily_actions_level="act")
    off, yahoo = _team(alerts, "Off"), _team(alerts, "Yahoo", provider="yahoo")
    football = _team(alerts, "Football", sport="nfl")
    _own(alerts, off, lineup_alerts_enabled=False)
    guest = _user(4, lineup_alerts_enabled=True)
    Guest.create(user=guest.user_id, token_hash="x" * 64)
    looks_only = _team(guest)

    assert pre_game.next_times(clock.at) == {
        mine.team_id: et(DAY, 18), mine_too.team_id: et(DAY, 16, 30), theirs.team_id: et(DAY, 16, 30)}
    assert [pre_game.on_team(t.team_id) for t in (mine, theirs, off, yahoo, football, saved_nothing, looks_only)] == [
        True, True, False, False, False, False, False]
    # After the first tip of the night, whatever else is still to start; and on a day with no games
    for now in (et(DAY, 19, 5), et(date(2026, 12, 31), 12)):
        assert pre_game.next_times(now)[mine.team_id] == et(NEXT, 18, 30)
    assert pre_game.next_times(et(DAY, 18, 10))[mine.team_id] == et(DAY, 18, 10)        # due, so now
    assert pre_game.next_times(et(NEXT, 20)) == {}                                      # nothing on the schedule after it


def test_the_flows_list_has_a_team_once_at_the_sooner_of_its_two_times(clock, monkeypatch):
    me = _user(1, lineup_alerts_enabled=True, alert_minutes_before=60)
    both, dimes = _team(me), _team(me, "Dime's alone")
    _own(me, dimes, lineup_alerts_enabled=False)
    at = datetime(2026, 12, 30, 20, tzinfo=timezone.utc)
    for team in (both, dimes):
        Autopilot.create(team_id=team.team_id, user_id=me.user_id, created_at=at, updated_at=at, active_since=at, next_checkin_at=at)
    assert team_flow.times(clock.at) == {both.team_id: at, dimes.team_id: at}
    Autopilot.update(next_checkin_at=et(DAY, 23)).execute()
    got = team_flow.times(clock.at)
    assert got == {both.team_id: et(DAY, 18), dimes.team_id: et(DAY, 23)}
    listed = {t.key: t.due_at for t in flow_timers._read(clock.at) if t.object == "Team"}
    assert listed == {str(team_id): when for team_id, when in got.items()}


# ------------------------------- a look ------------------------------- #


def test_a_look_through_the_day(clock, sends):
    me = _user(1, lineup_alerts_enabled=True, alert_minutes_before=60, daily_actions_level="act")
    team = _team(me)

    def look():
        return run(team_flow.look(team.team_id, LookAtTeam(verdicts=[], news=[])))

    assert look().due_at == et(DAY, 16, 30) and sends.asked == []
    clock.at = et(DAY, 16, 30)
    assert look().due_at == et(DAY, 18)
    clock.at = et(DAY, 18)
    sends.told = NotificationResult(False, error="unreachable")
    assert look().due_at == et(DAY, 18, 15)
    assert (_row(team).status, _row(team).error_message, _row(team).sent_at) == ("failed", "unreachable", None)
    clock.at, sends.told = et(DAY, 18, 15), NotificationResult(True)
    assert look().due_at == et(NEXT, 17)
    assert look().did == "nothing was due"
    assert sends.asked == [("daily_actions", team.team_id), ("lineup", team.team_id, False), ("lineup", team.team_id, False)]
    row = _row(team)            # the same row, over what the failed try left
    assert (row.status, row.error_message, row.sent_at) == ("sent", None, et(DAY, 18, 15).replace(tzinfo=None))
    assert json.loads(row.alert_data)["moves"][0]["name"] == "Victor Wembanyama"
    assert _row(team, "daily_actions").status == "skipped" and NotificationLog.select().count() == 2


def test_a_lineup_the_writer_took_before_its_process_died_is_told_once(clock, sends):
    me = _user(1, lineup_alerts_enabled=True, auto_lineup_enabled=True)
    team, clock.at = _team(me), et(DAY, 18)
    _took(me, team, "auto", "failed")
    _took(me, team, "manual")
    _took(me, team, "auto", "applied_unverified")
    assert run(pre_game.look(team.team_id)).did == ["lineup: applied"]
    [(user_id, key, about)] = sends.alerts
    assert (user_id, key, about["kind"]) == (me.user_id, f"lineup/{team.team_id}/{DAY}/applied", "auto_lineup")
    assert "Victor Wembanyama" in about["body"] and sends.asked == []
    data = json.loads(_row(team, "auto_lineup").alert_data)
    assert data["verified"] is False and [m["to_slot"] for m in data["moves"]] == ["UT"]


def test_a_lineup_taken_right_before_the_window_closed_makes_the_team_due_until_it_is_told(clock, sends):
    me = _user(1, lineup_alerts_enabled=True, auto_lineup_enabled=True)
    team, other, clock.at = _team(me), _team(me, "Nothing sent"), et(DAY, 18, 50)
    _took(me, team, "auto")
    _took(me, other, "auto", "failed")
    _took(me, other, "manual")
    assert pre_game.next_times(clock.at) == {team.team_id: clock.at, other.team_id: et(NEXT, 18)}
    assert run(pre_game.look(team.team_id)) == pre_game.Looked(["lineup: applied"], et(NEXT, 18))
    assert len(sends.alerts) == 1 and sends.asked == [] and pre_game.next_times(clock.at)[team.team_id] == et(NEXT, 18)


def test_daily_actions_sent_before_their_process_died_are_told_with_the_rest(clock, sends):
    me = _user(1, lineup_alerts_enabled=False, daily_actions_level="act")
    team, clock.at = _team(me), et(DAY, 17)
    _took(me, team, "daily_actions", moves=[{"player_id": WEMBY_ESPN, "from_slot_id": 12, "to_slot_id": 13}])
    _took(me, team, "daily_actions", kind="transaction", moves=[{"player_id": IDLE_ESPN, "action": "add", "name": "Free Agent"}])
    assert run(pre_game.look(team.team_id)).did == ["daily_actions: applied"]
    [(_, key, about)] = sends.alerts
    assert key == f"daily-actions/{team.team_id}/{DAY}"
    assert "Moved Victor Wembanyama to IR" in about["body"] and "Picked up Free Agent" in about["body"]
    assert _row(team, "daily_actions").status == "sent"


@pytest.fixture
def roster(monkeypatch):
    """What ESPN's roster shows: each player's slot. `reads` counts how often it was asked."""
    r = SimpleNamespace(slots={}, reads=0, day=DAY)

    async def read_lineup(team_id, league_info, *, fallback_slot_counts=None):
        r.reads += 1
        return SimpleNamespace(nba_date=r.day.isoformat(), players=[
            SimpleNamespace(player_id=player, lineup_slot_id=slot) for player, slot in r.slots.items()])
    monkeypatch.setattr(lineup_editor_service, "get_provider_adapter", lambda provider: SimpleNamespace(read_lineup=read_lineup))
    return r


def _rows(team):
    return [(row.status, row.error) for row in RosterMove.select().where(RosterMove.team == team.team_id).order_by(RosterMove.id)]


def test_a_lineup_sent_twice_without_an_answer_is_told_once_when_espn_shows_it(clock, sends, roster):
    me = _user(1, lineup_alerts_enabled=True, auto_lineup_enabled=True)
    team, clock.at, roster.slots = _team(me), et(DAY, 18, 50), {WEMBY_ESPN: 11}
    _took(me, team, "auto", "failed", error=MAY_BE_MADE)
    _took(me, team, "auto", "failed", error="in_flight")
    assert pre_game.next_times(clock.at) == {team.team_id: clock.at}
    assert run(pre_game.look(team.team_id)) == pre_game.Looked(["lineup: applied"], et(NEXT, 18))
    assert _rows(team) == [("failed", MAY_BE_MADE), ("applied", None)] and sends.asked == []      # one lineup a day counts
    assert [key for _, key, _ in sends.alerts] == [f"lineup/{team.team_id}/{DAY}/applied"]


def test_a_lineup_without_an_answer_that_espn_doesnt_show_is_set_again_in_time_and_told_of_after(clock, sends, roster):
    me = _user(1, lineup_alerts_enabled=True, auto_lineup_enabled=True)
    team, clock.at, roster.slots = _team(me), et(DAY, 18), {WEMBY_ESPN: 12}
    _took(me, team, "auto", "failed", error="in_flight")
    sends.lineup = LineupEvaluationData(outcome="failed", reason="ESPN_ERROR")
    assert run(pre_game.look(team.team_id)).due_at == et(DAY, 18, 15) and sends.asked == [("lineup", team.team_id, True)]
    clock.at = et(DAY, 18, 50)
    assert run(pre_game.look(team.team_id)) == pre_game.Looked(["lineup: failed"], et(NEXT, 18))
    [(_, _, about)] = sends.alerts
    assert "ESPN's answer never came" in about["body"] and "Victor Wembanyama" in about["body"] and len(sends.asked) == 1


def test_what_espn_cant_have_taken_isnt_asked_about(clock, sends, roster):
    me = _user(1, lineup_alerts_enabled=True, auto_lineup_enabled=True)
    team, clock.at, roster.slots = _team(me), et(DAY, 18, 50), {WEMBY_ESPN: 11}
    for status, error in (("failed", "Lineup write service unavailable — try again in a minute"), ("failed", "provider_auth_rejected"),
                          ("failed", "No answer from ESPN, and the roster doesn't show it"), ("rejected", "locked")):
        _took(me, team, "auto", status, error=error)
    assert pre_game.next_times(clock.at) == {team.team_id: et(NEXT, 18)}
    clock.at = et(DAY, 18)
    run(pre_game.look(team.team_id))
    assert roster.reads == 0 and sends.asked == [("lineup", team.team_id, True)]


def test_daily_actions_without_an_answer_are_told_by_what_espns_roster_shows(clock, sends, roster):
    me = _user(1, lineup_alerts_enabled=False, daily_actions_level="act")
    team, clock.at, roster.slots = _team(me), et(DAY, 17), {WEMBY_ESPN: 13, IDLE_ESPN: 12}
    pickup = [{"player_id": IDLE_ESPN, "action": "add", "name": "Free Agent"}]
    _took(me, team, "daily_actions", "failed", error=MAY_BE_MADE, moves=[{"player_id": WEMBY_ESPN, "from_slot_id": 12, "to_slot_id": 13}])
    _took(me, team, "daily_actions", "failed", kind="transaction", error=MAY_BE_MADE, moves=[
        {"player_id": 901, "action": "add", "name": "Never Came"}])
    _took(me, team, "daily_actions", "failed", kind="transaction", error=MAY_BE_MADE, moves=pickup)
    _took(me, team, "daily_actions", kind="transaction", moves=pickup)          # the same one, made at the next try
    assert run(pre_game.look(team.team_id)).did == ["daily_actions: applied"]
    [(_, _, about)] = sends.alerts
    assert "Moved Victor Wembanyama to IR" in about["body"] and about["body"].count("Picked up Free Agent") == 1
    assert "Never Came" not in about["body"] and roster.reads == 1
    assert [status for status, _ in _rows(team)] == ["applied", "failed", "failed", "applied"]


def test_a_roster_of_another_day_says_nothing_of_what_was_sent(clock, sends, roster):
    me = _user(1, lineup_alerts_enabled=True, auto_lineup_enabled=True)
    team, clock.at, roster.slots, roster.day = _team(me), et(DAY, 18), {WEMBY_ESPN: 11}, NEXT
    _took(me, team, "auto", "failed", error="in_flight")
    run(pre_game.look(team.team_id))
    assert _rows(team) == [("failed", "in_flight")] and sends.asked == [("lineup", team.team_id, True)]


# ------------------------------- the morning after ------------------------------- #


@pytest.fixture
def last_night(monkeypatch):
    said = []
    monkeypatch.setattr(pre_game, "LAST_NIGHT", lambda ok, *, saw, why, night, detail: said.append((ok, saw, night, detail["teams"])))
    return said


def test_a_team_nobody_looked_at_last_night_is_named(last_night, clock):
    me = _user(1, lineup_alerts_enabled=True, daily_actions_level="act")
    looked, half, missed, new = (_team(me, name) for name in ("Looked", "Half", "Missed", "Changed since"))
    _own(me, half, daily_actions_level="off")
    for team, log_type, status in ((looked, "auto_lineup", "sent"), (looked, "daily_actions", "failed"), (half, "lineup_alert", "skipped")):
        NotificationLog.create(user=me.user_id, team_id=team.team_id, notification_type=log_type, notification_date=DAY, status=status)
    _own(me, new, alert_minutes_before=60)
    for table in (NotificationPreference, NotificationTeamPreference):          # a save stamps the row with the real clock
        table.update(updated_at=datetime(2026, 10, 1)).execute()
    NotificationTeamPreference.update(updated_at=datetime(2026, 12, 31, 4)).where(
        NotificationTeamPreference.team_id == new.team_id).execute()
    pre_game.check_last_night(et(DAY + timedelta(days=1), 3, 5))
    assert last_night == [(False, 1, DAY, [missed.team_id])]
    Team.delete().where(Team.team_id == missed.team_id).execute()
    pre_game.check_last_night(et(DAY + timedelta(days=1), 3, 5))
    assert last_night[1:] == [(True, 0, DAY, [])]
    pre_game.check_last_night(et(NEXT, 3, 5))                # no games the night before: nothing to say
    assert len(last_night) == 2


# ------------------------------- what comes in ------------------------------- #


@pytest.fixture
def dimes(clock, monkeypatch):
    """Two teams Dime listens on, one of them with Wemby; one paused with him; one whose late scratches it leaves alone."""
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "autopilot_enabled", True)
    me = _user(1, lineup_alerts_enabled=False)
    monkeypatch.setattr(settings, "ai_agent_user_ids", [me.user_id])
    monkeypatch.setattr(facts_flow, "_now", lambda: clock.at)
    teams = {}
    for name, rows, paused, players in (("has him", ["late_scratch"], None, [WEMBY, 7]), ("hasn't", ["late_scratch"], None, [7]),
                                        ("paused", ["late_scratch"], clock.at, [WEMBY]), ("not at AI", [], None, [WEMBY])):
        teams[name] = team = _team(me, name)
        Autopilot.create(team_id=team.team_id, user_id=me.user_id, created_at=clock.at, updated_at=clock.at,
                         active_since=clock.at, next_checkin_at=clock.at, ai_rows=rows, paused_at=paused)
        for player in players:
            db.execute_sql("INSERT INTO nba.players (id, name, name_normalized, created_at, updated_at) VALUES (%s, %s, %s, now(),"
                           " now()) ON CONFLICT DO NOTHING", (player, f"P{player}", f"p{player}"))
            db.execute_sql("INSERT INTO usr.autopilot_rosters (team_id, player_id) VALUES (%s, %s)", (team.team_id, player))
    teams["alerts"] = _team(me, "alerts")
    _own(me, teams["alerts"], lineup_alerts_enabled=True)
    _team(me, "nothing on")
    return teams


def _news(item, kind, published, *players):
    db.execute_sql("INSERT INTO nba.news_items (id, source, source_item_id, kind, headline, published_at) VALUES"
                   " (%s, 'espn', %s, %s, 'h', %s)", (item, str(item), kind, published))
    for player in players:
        db.execute_sql("INSERT INTO nba.news_item_players (news_item_id, player_id, linked_by) VALUES (%s, %s, 'name')",
                       (item, player))


def test_a_verdict_and_news_go_to_the_teams_dime_listens_on_that_have_the_player(dimes, clock):
    _news(40, "injury", clock.at, WEMBY, 7)
    _news(41, "injury", clock.at - timedelta(days=9), 7)
    _news(42, "injury", clock.at, 7)
    wemby, other = VerdictKey(player_id=WEMBY, game_date=DAY), VerdictKey(player_id=99, game_date=DAY)
    got = run(facts_flow.take(CameIn(verdicts=[wemby, other], news=[40, 41, 42])))
    assert {h.team_id: (h.heard.verdicts, h.heard.news) for h in got.heard} == {
        dimes["has him"].team_id: ([wemby], [40, 42]), dimes["hasn't"].team_id: ([], [40, 42])}
    assert got.timed == [] and run(facts_flow.take(CameIn(verdicts=[other], news=[]))).heard == []


def test_a_schedule_that_moved_has_every_team_with_a_time_look_again(dimes, clock):
    got = run(facts_flow.take(CameIn(verdicts=[], news=[], schedule_moved=True)))
    assert got.heard == [] and {(t.object, t.key, t.due_at) for t in got.timed} == {
        ("Team", str(dimes[name].team_id), clock.at) for name in ("has him", "hasn't", "not at AI", "alerts")}


def test_nothing_is_heard_while_dimes_events_are_off(dimes, monkeypatch):
    monkeypatch.setattr(settings, "ai_enabled", False)
    got = run(facts_flow.take(CameIn(verdicts=[VerdictKey(player_id=WEMBY, game_date=DAY)], news=[])))
    assert got.heard == [] and got.timed == []
