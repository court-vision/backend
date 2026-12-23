"""
services/flow_emails.py: who hears what became of a pickup or a lane's decision. The recipient's
queries and the sends are stubbed.
"""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from schemas.scheduled_pickup import LaneNotice, PickupLane, PickupResult, ScheduledPickupPlayer
from services import flow_emails
from services.notification_service import NotificationResult

WEMBY = ScheduledPickupPlayer(player_id=5104157, name="Victor Wembanyama", team="SAS", nba_player_id=1641705)
HOLDER = ScheduledPickupPlayer(player_id=4278073, name="Keldon Johnson", team="SAS")


def result(outcome, *, lane=None, **extra):
    return PickupResult(pickup_id=1, team_id=21, user_id=11, team_name="Minomjep", outcome=outcome, add=WEMBY,
                        nba_date=date(2026, 12, 12), scoring_period_id=55, lane=lane, **extra)


def notice(notify="email", action="paused"):
    return LaneNotice(lane_id=7, team_id=21, user_id=11, team_name="Minomjep", notify=notify, action=action,
                      reason="holder_gone", holder=HOLDER, nba_date=date(2026, 12, 12))


@pytest.fixture
def mail(monkeypatch):
    state = SimpleNamespace(sent=[], gone=False, answer=NotificationResult(success=True, error=None))

    async def run_db(_name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def sender(kind):
        def send(self, user, team, body, prefs=None):
            state.sent.append((kind, team.team_id, body, prefs))
            if isinstance(state.answer, Exception):
                raise state.answer
            return state.answer
        return send

    monkeypatch.setattr(flow_emails, "run_db", run_db)
    monkeypatch.setattr(flow_emails, "recipient", lambda user_id, team_id: None if state.gone else (
        "user", SimpleNamespace(team_id=team_id), "prefs"))
    monkeypatch.setattr(flow_emails.NotificationService, "__init__", lambda self: None)
    monkeypatch.setattr(flow_emails.NotificationService, "send_scheduled_pickup_result", sender("pickup"))
    monkeypatch.setattr(flow_emails.NotificationService, "send_stream_lane_notice", sender("lane"))
    return state


@pytest.mark.unit
@pytest.mark.parametrize("outcome", ["executed", "skipped", "failed", "expired"])
def test_a_settled_pickup_is_told_with_the_body_the_email_reads(mail, outcome):
    lane = PickupLane(lane_id=4, notify="email", projected=HOLDER, why="as_projected")
    assert asyncio.run(flow_emails.pickup_result(result(outcome, lane=lane, seated_slot="UT")))
    ((kind, team_id, body, prefs),) = mail.sent
    assert (kind, team_id, prefs) == ("pickup", 21, "prefs")
    assert body["add"]["name"] == "Victor Wembanyama" and body["nba_date"] == "2026-12-12"
    assert body["seated_slot"] == "UT" and body["lane"]["projected"]["name"] == "Keldon Johnson"


@pytest.mark.unit
def test_a_deferred_pickup_and_a_desk_only_lane_are_quiet(mail):
    assert not asyncio.run(flow_emails.pickup_result(result("deferred")))
    assert not asyncio.run(flow_emails.pickup_result(result("executed", lane=PickupLane(lane_id=3, notify="desk"))))
    assert not asyncio.run(flow_emails.lane_notice(notice(notify="desk", action="blocked")))
    assert mail.sent == []


@pytest.mark.unit
def test_a_lane_s_notice_is_told(mail):
    assert asyncio.run(flow_emails.lane_notice(notice()))
    ((kind, _, body, _),) = mail.sent
    assert kind == "lane" and body["holder"]["name"] == "Keldon Johnson"


@pytest.mark.unit
@pytest.mark.parametrize("answer", [NotificationResult(success=False, error="resend 500"), RuntimeError("no template"),
                                    NotificationResult(success=True, error=None, muted=True)])
def test_an_email_that_does_not_go_fails_nothing(mail, answer):
    mail.answer = answer
    assert asyncio.run(flow_emails.pickup_result(result("executed"))) is False
    mail.gone = True
    assert asyncio.run(flow_emails.lane_notice(notice())) is False
