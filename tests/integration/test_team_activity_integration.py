"""
Integration: one team's activity log (services/team_activity_service.py) against the real
schema. Every kind of row it reads is written the way its own service writes it: roster
writes of each source, a scheduled pickup with its two audit rows, a lane's events, one of
Dime's check-ins with a call and a sent move, and the alert emails (whose table keeps naive
UTC times). The log is one team's, inside its window, newest first. ESPN's side is joined
to those rows as they are stored (ESPN's answer is stood in for; its parse is
tests/unit/test_espn_transactions.py).
"""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from api.deps import OwnedTeamContext
from db.models.autopilot import AiCheckin, AiDecision, AutopilotAction
from cv_core.db.models.nba.players import Player
from cv_core.db.models.notifications import NotificationLog
from db.models.roster_moves import RosterMove
from db.models.scheduled_pickups import ScheduledPickup
from db.models.stream_lanes import StreamLane, StreamLaneEvent
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.ai import conversations
from services.team_activity_service import TeamActivityService

pytestmark = [pytest.mark.integration]

DAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)
BE, UT = 12, 11


def run(coro):
    return asyncio.run(coro)


def ago(**delta):
    return NOW - timedelta(**delta)


def _user(n):
    return User.create(email=f"act{n}@courtvision.dev", clerk_user_id=f"user_act_{n}", created_at=ago(days=30))


def _team(user, name="Mine", **more):
    info = {"provider": "espn", "league_id": 1234, "team_name": name, "year": 2027, **more}
    return Team.create(user_id=user.user_id, team_identifier=f"1234{name}", league_info=json.dumps(info))


def _context(team, user):
    return OwnedTeamContext(team_id=team.team_id, user_id=user.user_id, league_info_json="{}", league_id=None,
                            league=None)


def _write(team, user, source, at, *, kind="lineup", status="applied", moves=None, error=None, trigger=None,
           nba_date=DAY):
    return RosterMove.create(user=user.user_id, team=team.team_id, nba_date=nba_date, scoring_period_id=31,
                             source=source, kind=kind, status=status, moves=moves or [], error=error,
                             trigger_player_id=trigger, created_at=at)


def _pickup(team, user, at, *, status="executed", audit=None, seat=None, lane=None, by_dime=False):
    return ScheduledPickup.create(
        user=user.user_id, team=team.team_id, add_player_id=501, drop_player_id=502, add_name="Ayo Dosunmu",
        add_team="CHI", drop_name="Kyle Anderson", drop_team="MIA", scoring_period_id=31, nba_date=DAY,
        not_before_at=at, status=status, audit_id=audit.id if audit else None,
        lineup_audit_id=seat.id if seat else None, seated_slot_id=UT if status == "executed" else None,
        created_at=at - timedelta(hours=6), updated_at=at, executed_at=at if status == "executed" else None,
        lane_id=lane.id if lane else None, made_by_autopilot=by_dime)


def _lane(team, user):
    return StreamLane.create(user=user.user_id, team=team.team_id, holder_player_id=501, holder_name="Ayo Dosunmu",
                             original_player_id=502, original_name="Kyle Anderson", start_period=30, end_period=36,
                             end_date=DAY + timedelta(days=3), next_period=32)


def _event(lane, action, at, **fields):
    return StreamLaneEvent.create(lane=lane.id, scoring_period_id=31, nba_date=DAY, action=action, created_at=at,
                                  **fields)


def _email(team, user, type, at, *, day=DAY, status="sent", data=None):
    naive = at.replace(tzinfo=None)
    return NotificationLog.create(user=user.user_id, team_id=team.team_id, notification_type=type,
                                  notification_date=day, status=status, alert_data=json.dumps(data or {}),
                                  created_at=naive, sent_at=naive if status == "sent" else None)


def _start(espn_id):
    return {"player_id": espn_id, "from_slot_id": BE, "to_slot_id": UT, "role": "start", "note": "vs LAL"}


def _log(team, user, **kwargs):
    resp = run(TeamActivityService.for_team(_context(team, user), now=NOW, **kwargs))
    assert resp.status == "success"
    return resp.data


class TestTheLog:
    def test_one_team_s_week_from_every_table(self, integration_db):
        user = _user(1)
        team = _team(user)
        Player.create(id=1501, espn_id=501, name="Ayo Dosunmu", name_normalized="ayo dosunmu")
        Player.create(id=2544, espn_id=1966, name="LeBron James", name_normalized="lebron james")

        # Roster writes, one of each source
        mine = _write(team, user, "manual", ago(hours=1), kind="transaction",
                      moves=[{"player_id": 501, "action": "add", "name": "Ayo Dosunmu"}])
        auto = _write(team, user, "auto", ago(hours=5), moves=[_start(501)])
        scratch = _write(team, user, "availability", ago(hours=4), moves=[_start(777)], trigger=2544)
        daily = _write(team, user, "daily_actions", ago(hours=9), status="rejected", error="ROSTER_LOCKED")
        # A scheduled pickup and the two writes it made
        add = _write(team, user, "scheduled", ago(hours=7), kind="transaction")
        seat = _write(team, user, "scheduled", ago(hours=7))
        lane = _lane(team, user)
        made = _pickup(team, user, ago(hours=7), audit=add, seat=seat, lane=lane)
        _event(lane, "started", ago(days=2))
        _event(lane, "switch", ago(hours=8), pickup_id=made.id, add_player_id=501, add_name="Ayo Dosunmu")
        kept = _event(lane, "keep", ago(hours=30))
        # Dime: a check-in with two calls, and the write one of them sent
        conv = run(conversations.create(user.user_id, team.team_id, kind=conversations.CHECKIN, title="Morning"))
        checkin = AiCheckin.create(team_id=team.team_id, user_id=user.user_id, kind="morning", nba_date=DAY,
                                   manual=False, due_at=ago(hours=12), state="done", started_at=ago(hours=12),
                                   finished_at=ago(hours=11, minutes=57), conversation_id=conv.id)
        for call in ("hold", "change"):
            decision = AiDecision.create(checkin_id=checkin.id, user_id=user.user_id, team_id=team.team_id,
                                         area="lineup", automation="none", call=call, summary="s", reason="r")
        sent = _write(team, user, "autopilot", ago(hours=11, minutes=58), moves=[_start(501)])
        AutopilotAction.create(team_id=team.team_id, user_id=user.user_id, checkin_id=checkin.id,
                               decision_id=decision.id, capability="lineup", kind="lineup", nba_date=DAY,
                               outcome="sent", message="sent", audit_id=sent.id)
        AiCheckin.create(team_id=team.team_id, user_id=user.user_id, kind="pre_lock", nba_date=DAY, manual=False,
                         due_at=ago(minutes=5), state="running", started_at=ago(minutes=5))
        # Emails: auto-lineup's summary, an alert the day before, one that never went out
        _email(team, user, "auto_lineup", ago(hours=5), data={"moves": [{}], "unfilled": []})
        alert = _email(team, user, "lineup_alert", ago(hours=28), day=DAY - timedelta(days=1),
                       data={"moves": [{}, {}], "unfilled": [{}]})
        _email(team, user, "lineup_alert", ago(hours=50), day=DAY - timedelta(days=2), status="skipped")

        data = _log(team, user)

        assert [e.id for e in data.entries] == [
            f"w:{mine.id}", f"w:{scratch.id}", f"w:{auto.id}", f"p:{made.id}", f"w:{daily.id}",
            f"c:{checkin.id}", f"w:{sent.id}", f"e:{alert.id}", f"l:{kept.id}", f"l:{kept.id - 2}",
        ]
        assert (data.team_id, data.more, data.since) == (team.team_id, False, NOW - timedelta(days=7))
        by = {e.id: e for e in data.entries}

        assert by[f"w:{mine.id}"].by == "you"
        fill = by[f"w:{auto.id}"]
        assert (fill.by, fill.write.emailed, fill.at) == ("auto_lineup", True, ago(hours=5))
        assert [(m.name, m.nba_player_id, m.from_slot, m.to_slot) for m in fill.write.moves] == \
            [("Ayo Dosunmu", 1501, "BE", "UT")]
        late = by[f"w:{scratch.id}"]
        assert (late.by, late.write.trigger, late.write.moves[0].name) == ("late_scratch", "LeBron James", "777")
        assert (by[f"w:{daily.id}"].by, by[f"w:{daily.id}"].write.error) == ("daily_actions", "ROSTER_LOCKED")

        pick = by[f"p:{made.id}"]
        assert (pick.by, pick.pickup.status, pick.pickup.add.nba_player_id, pick.pickup.seated_slot) == \
            ("stream_lane", "executed", 1501, "UT")
        assert (by[f"l:{kept.id}"].lane_event.action, by[f"l:{kept.id}"].spot, pick.spot) == \
            ("keep", "Kyle Anderson", "Kyle Anderson")

        dime = by[f"c:{checkin.id}"]
        assert (dime.by, dime.conversation_id, dime.at) == ("dime", conv.id, ago(hours=11, minutes=57))
        assert (dime.checkin.decisions, dime.checkin.changes, dime.checkin.sent) == (2, 1, 1)
        assert (by[f"w:{sent.id}"].by, by[f"w:{sent.id}"].conversation_id) == ("dime", conv.id)

        mail = by[f"e:{alert.id}"]
        assert (mail.by, mail.at, mail.email.moves, mail.email.unfilled) == ("alerts", ago(hours=28), 2, 1)

    def test_the_log_is_one_team_s_and_stops_at_its_window(self, integration_db):
        user = _user(2)
        team, other = _team(user), _team(user, "Other")
        stranger = _user(3)
        theirs = _team(stranger, "Theirs")
        inside = _write(team, user, "manual", ago(days=6, hours=23))
        _write(team, user, "manual", ago(days=7, minutes=1))
        _write(other, user, "manual", ago(hours=1))
        _write(theirs, stranger, "auto", ago(hours=1))
        _pickup(other, user, ago(hours=2))
        _event(_lane(theirs, stranger), "keep", ago(hours=3))
        _email(other, user, "lineup_alert", ago(hours=4))
        AiCheckin.create(team_id=other.team_id, user_id=user.user_id, kind="morning", nba_date=DAY, manual=False,
                         due_at=ago(hours=5), state="done", started_at=ago(hours=5))

        assert [e.id for e in _log(team, user).entries] == [f"w:{inside.id}"]
        wider = _log(team, user, days=14)
        assert len(wider.entries) == 2 and wider.since == NOW - timedelta(days=14)

    def test_the_cap_keeps_the_newest(self, integration_db):
        user = _user(4)
        team = _team(user)
        rows = [_write(team, user, "manual", ago(minutes=10 * n)) for n in range(1, 5)]

        data = _log(team, user, limit=2)

        assert ([e.id for e in data.entries], data.more) == ([f"w:{rows[0].id}", f"w:{rows[1].id}"], True)

    def test_a_team_with_nothing_logged_reads_as_an_empty_log(self, integration_db):
        user = _user(5)
        data = _log(_team(user), user)
        assert (data.entries, data.more) == ([], False)

    def test_espn_s_side_is_joined_to_the_rows_as_they_are_stored(self, integration_db, monkeypatch):
        from types import SimpleNamespace

        from cv_core import schedule_service
        from services import espn_transactions
        from services.espn_transactions import Item, Transaction

        user = _user(5)
        team = _team(user, espn_team_id=4)
        Player.create(id=1501, espn_id=501, name="Ayo Dosunmu", name_normalized="ayo dosunmu")
        Player.create(id=1502, espn_id=502, name="Kyle Anderson", name_normalized="kyle anderson")
        swap = _write(team, user, "manual", ago(hours=1), kind="transaction",
                      moves=[{"player_id": 501, "action": "add", "name": "Ayo Dosunmu"},
                             {"player_id": 502, "action": "drop", "name": "Kyle Anderson"}])
        seat = _write(team, user, "auto", ago(hours=5), moves=[_start(501)])

        def filed(id, at, items, *, type="FREEAGENT", period=31, espn_team=4):
            return Transaction(id=id, team_id=espn_team, at=at, scoring_period_id=period, type=type,
                               status="EXECUTED", items=tuple(items))
        listed = [
            # ESPN's record of the two writes above, stamped seconds after each row
            filed("t-swap", ago(hours=1) + timedelta(seconds=3),
                  [Item("add", 501, None, BE), Item("drop", 502, UT, None)]),
            filed("t-seat", ago(hours=5) + timedelta(seconds=2), [Item("lineup", 501, BE, UT)], type="ROSTER"),
            # tomorrow's lineup set on ESPN itself, and another team's add
            filed("t-espn", ago(hours=3), [Item("lineup", 502, UT, BE), Item("lineup", 777, BE, UT)],
                  type="FUTURE_ROSTER", period=32),
            filed("t-other", ago(hours=2), [Item("add", 502, None, BE)], espn_team=9),
        ]
        asked = []

        async def read_days(league_info, periods, *, today, version):
            periods = list(periods)
            asked.append((league_info.league_id, league_info.espn_team_id, periods[0], periods[-1], today))
            return listed, True
        monkeypatch.setattr(espn_transactions, "read_days", read_days)
        monkeypatch.setattr(schedule_service, "get_season_bounds", lambda season=None: SimpleNamespace(
            espn_year=2027, opening_night=date(2026, 10, 20), regular_season_end=date(2027, 4, 11)))

        data = _log(team, user, espn=True)

        assert asked == [(1234, 4, 24, 37, 31)]
        assert ([e.id for e in data.entries], data.espn_read) == ([f"w:{swap.id}", "x:t-espn", f"w:{seat.id}"], True)
        made = data.entries[1]
        assert (made.by, made.kind, made.at, made.nba_date, made.espn.how) == \
            ("espn", "espn", ago(hours=3), DAY + timedelta(days=1), "roster")
        assert [(m.name, m.nba_player_id, m.action, m.from_slot, m.to_slot) for m in made.espn.moves] == [
            ("Kyle Anderson", 1502, "bench", "UT", "BE"), ("777", None, "start", "BE", "UT")]
        assert _log(team, user).espn_read is None
