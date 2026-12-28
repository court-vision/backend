"""
NotificationService and push (migrations 0074, 0076), without a database: what each alert's push says
(title, a line of body, the page a tap opens, its tag), and the channels over a faked account (its
pick per kind of alert, and devices) and a faked push service. Off sends nothing. Without a VAPID key
the pick is still read, a push pick emails, and the devices are not read. The rows' bookkeeping
against Postgres is tests/integration/test_push_devices_integration.py.
"""

import contextlib
import json
from datetime import date
from types import SimpleNamespace

import pytest
from cv_core import notifications as sender
from cv_core.web_push import PushOutcome
from cv_core.alert_channels import pushes
from pydantic import SecretStr

from cv_core.db import alerts
from cv_core.db.models import notifications as models
from cv_core.notifications import NotificationResult
from services import notification_service
from services.notification_service import NotificationService

pytestmark = pytest.mark.unit

USER = SimpleNamespace(user_id=42, email="owner@courtvision.dev")
TEAM = SimpleNamespace(team_id=7, league_info=json.dumps({"team_name": "Wemby's Team"}))
DEVICES = [SimpleNamespace(id=1, user_id=42, endpoint="https://web.push.apple.com/a", p256dh="k", auth="a"),
           SimpleNamespace(id=2, user_id=42, endpoint="https://fcm.googleapis.com/fcm/send/b", p256dh="k", auth="a")]

START_WEMBY = {"player_id": 1, "name": "Victor Wembanyama", "role": "start", "to_slot": "C", "note": "vs LAL · 7:30 PM"}
BENCH = {"player_id": 2, "name": "Bench Guy", "role": "bench", "note": "no game today"}


@pytest.fixture
def account(monkeypatch):
    """A keyed service, the account's channel (`mode` for every kind, `picks` per kind) and devices, the
    push service's answers, the emails, and which (kind, team) each alert was routed as."""
    state = SimpleNamespace(mode="both", picks={}, devices=list(DEVICES), answers={}, pushed=[], emails=[],
                            recorded=[], routed=[], email_ok=True)
    monkeypatch.setattr(notification_service.settings, "vapid_private_key", SecretStr("key"), raising=False)

    real_route = NotificationService._route

    def route(self, user_id, kind, team_id):
        if user_id is None:
            return real_route(self, user_id, kind, team_id)  # answers without the database
        state.routed.append((kind, team_id))
        channel = state.picks.get(kind, state.mode)
        return channel, (state.devices if pushes(channel) else [])

    def push(endpoint, p256dh, auth, payload, *, private_key, subject, **kw):
        assert private_key == "key"
        state.pushed.append((endpoint, payload))
        return state.answers.get(endpoint, PushOutcome(ok=True, status=201))

    def email(self, to, subject, body):
        state.emails.append((to, subject, body))
        return NotificationResult(success=state.email_ok, message_id="m1" if state.email_ok else None,
                                  error=None if state.email_ok else "resend down")

    monkeypatch.setattr(NotificationService, "_route", route)
    monkeypatch.setattr(NotificationService, "_record_pushes", lambda self, d, o: state.recorded.append(o))
    monkeypatch.setattr(NotificationService, "_send_email", email)
    monkeypatch.setattr(sender, "send_push", push)
    return state


def payload(state):
    return state.pushed[0][1]


# ---- delivery ----


@pytest.fixture
def rows(monkeypatch):
    """The account's and the team's preference rows as _route reads them, without a database; the
    devices are refused unless a test lists them."""
    state = SimpleNamespace(account=None, team=None, devices=None, sent=[])
    monkeypatch.setattr(alerts, "connection", contextlib.nullcontext)
    monkeypatch.setattr(models.NotificationPreference, "get_or_none", classmethod(lambda cls, *a: state.account))
    monkeypatch.setattr(models.NotificationTeamPreference, "get_or_none", classmethod(lambda cls, *a: state.team))

    class Devices:
        def where(self, *a):
            return self

        def order_by(self, *a):
            if state.devices is None:
                pytest.fail("the devices were read")
            return state.devices

    monkeypatch.setattr(models.PushSubscription, "select", classmethod(lambda cls, *a: Devices()))
    monkeypatch.setattr(NotificationService, "_send_email",
                        lambda self, to, s, b: state.sent.append(to) or NotificationResult(success=True, message_id="m"))
    return state


def test_without_a_key_a_push_pick_emails_and_no_device_is_read(monkeypatch, rows):
    monkeypatch.setattr(notification_service.settings, "vapid_private_key", None, raising=False)
    rows.account = SimpleNamespace(delivery="push", channels=None)
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.pushed == 0 and not result.muted and rows.sent == [USER.email]


def test_without_a_key_off_still_sends_nothing(monkeypatch, rows):
    monkeypatch.setattr(notification_service.settings, "vapid_private_key", None, raising=False)
    rows.account = SimpleNamespace(delivery="email", channels={"lineup_alert": "off"})
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.muted and rows.sent == []


def test_an_account_without_a_row_emails(rows):
    assert NotificationService()._route(42, "late_scratch", 7) == ("email", [])


def test_the_team_pick_wins_over_the_account_and_its_delivery(monkeypatch, rows):
    monkeypatch.setattr(notification_service.settings, "vapid_private_key", SecretStr("key"), raising=False)
    rows.account = SimpleNamespace(delivery="email", channels={"late_scratch": "off", "stream_lane": "both"})
    rows.team = SimpleNamespace(channels={"late_scratch": "push"})
    rows.devices = list(DEVICES)
    service = NotificationService()
    assert service._route(42, "late_scratch", 7) == ("push", DEVICES)
    # A kind the team leaves out is the account's; one neither picked is the delivery
    assert service._route(42, "stream_lane", 7) == ("both", DEVICES)
    rows.devices = None
    assert service._route(42, "dime_paused", 7) == ("email", [])


def test_unreadable_rows_email(monkeypatch, rows):
    def boom(cls, *a):
        raise RuntimeError("db down")

    monkeypatch.setattr(models.NotificationPreference, "get_or_none", classmethod(boom))
    assert NotificationService()._route(42, "late_scratch", 7) == ("email", [])


def test_off_sends_nothing_and_is_not_a_failure(account):
    account.picks = {"lineup_alert": "off"}
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.muted and account.pushed == [] and account.emails == []


def test_each_kind_goes_by_its_own_pick(account):
    account.mode, account.picks = "email", {"late_scratch": "push"}
    service = NotificationService()
    service.send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert account.pushed == [] and len(account.emails) == 1
    service.send_late_scratch_result(USER, TEAM, {"outcome": "applied", "player_name": "Victor Wembanyama",
                                                  "verdict": "out", "moves": [BENCH]})
    assert len(account.pushed) == 2 and len(account.emails) == 1
    assert account.routed == [("lineup_alert", 7), ("late_scratch", 7)]


def test_a_lanes_pickup_goes_by_the_stream_lane_pick(account):
    result = {"outcome": "executed", "add": {"name": "Victor Wembanyama"}, "nba_date": "2026-12-15"}
    service = NotificationService()
    service.send_scheduled_pickup_result(USER, TEAM, result)
    service.send_scheduled_pickup_result(USER, TEAM, {**result, "lane": {"last_day": False}})
    # The lane's bookkeeping failed, so only its id came through: still the lane's
    service.send_scheduled_pickup_result(USER, TEAM, {**result, "lane_id": 3, "lane": None})
    assert [kind for kind, _ in account.routed] == ["scheduled_pickup", "stream_lane", "stream_lane"]
    assert [p["kind"] for _, p in account.pushed[::2]] == ["scheduled_pickup", "stream_lane", "stream_lane"]


def test_a_pickup_result_carries_its_lane_even_when_the_lanes_details_failed():
    from services.scheduled_pickup_service import ScheduledPickupService

    row = SimpleNamespace(id=1, team_id=7, user_id=42, add_player_id=5, add_name="Victor Wembanyama",
                          add_team="SAS", drop_player_id=None, drop_name=None, drop_team=None,
                          nba_date=date(2026, 12, 19), scoring_period_id=60, lane_id=3)
    result = ScheduledPickupService._result(row, "executed", None, lane=None)
    assert result.lane_id == 3 and result.lane is None
    assert ScheduledPickupService._result(SimpleNamespace(**{**vars(row), "lane_id": None}), "executed",
                                          None).lane_id is None


def test_auto_lineup_that_could_not_apply_goes_by_the_auto_lineup_pick(account):
    NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM",
                                            extra_lines=["Auto-lineup could not apply these moves: x"],
                                            kind="auto_lineup")
    assert account.routed == [("auto_lineup", 7)] and payload(account)["kind"] == "auto_lineup"


def test_a_message_is_dime_pausing_unless_it_says_otherwise(account):
    NotificationService().send_message(USER.email, "Dime paused itself", "Body.", user_id=42, team_id=7)
    assert account.routed == [("dime_paused", 7)]


def test_both_pushes_every_device_and_emails(account):
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.pushed == 2 and result.message_id == "m1"
    assert [ep for ep, _ in account.pushed] == [d.endpoint for d in DEVICES] and len(account.emails) == 1
    assert len(account.recorded) == 1 and all(o.ok for o in account.recorded[0])


def test_push_alone_skips_the_email(account):
    account.mode = "push"
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.pushed == 2 and result.message_id is None and account.emails == []


def test_push_falls_back_to_email_when_no_push_is_taken(account):
    account.mode = "push"
    for d in DEVICES:
        account.answers[d.endpoint] = PushOutcome(ok=False, status=500, error="down")
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.pushed == 0 and len(account.emails) == 1


def test_push_with_no_device_emails(account):
    account.mode, account.devices = "push", []
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and account.pushed == [] and len(account.emails) == 1


def test_both_is_unsent_while_its_email_fails_even_when_the_push_went(account):
    # The caller's retry (lineup alerts) still sends the email the account asked for
    account.email_ok = False
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success is False and result.pushed == 2 and result.error == "resend down"


def test_email_only_never_pushes(account):
    account.mode = "email"
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and account.pushed == [] and len(account.emails) == 1


def test_a_message_without_a_user_only_emails(account, monkeypatch):
    monkeypatch.setattr(alerts, "connection", lambda: pytest.fail("the database was read"))
    result = NotificationService().send_message(USER.email, "Subject", "Body line.\n\n-- Court Vision")
    assert result.success and account.pushed == [] and len(account.emails) == 1


# ---- what each alert's push says ----


def test_lineup_alert(account):
    moves = [START_WEMBY, BENCH, {"player_id": 3, "name": "A", "role": "start", "to_slot": "G"},
             {"player_id": 4, "name": "B", "role": "bench"}]
    NotificationService().send_lineup_alert(USER, TEAM, moves, [], "7:30 PM")
    p = payload(account)
    assert p["title"] == "4 suggested lineup move(s) before today's games"
    assert p["body"] == ("Wemby's Team: Start Victor Wembanyama at C (vs LAL · 7:30 PM); Bench Bench Guy "
                         "(no game today); Start A at G and 1 more")
    assert p["url"] == "/home" and p["tag"] == "lineup:7" and p["kind"] == "lineup_alert" and p["team_id"] == 7


def test_auto_lineup_summary_unconfirmed(account):
    NotificationService().send_auto_lineup_summary(USER, TEAM, [START_WEMBY], [], "7:30 PM", verified=False)
    p = payload(account)
    assert p["title"] == "Court Vision set your lineup for Wemby's Team: 1 move(s)"
    assert p["body"] == "Not yet confirmed by ESPN. Start Victor Wembanyama at C (vs LAL · 7:30 PM)"
    assert p["kind"] == "auto_lineup" and p["tag"] == "lineup:7"


def test_scheduled_pickup_says_what_was_made(account):
    result = {"outcome": "executed", "add": {"name": "Victor Wembanyama"}, "drop": {"name": "Bench Guy"},
              "nba_date": "2026-12-15", "seated_slot": "C", "verified": True}
    NotificationService().send_scheduled_pickup_result(USER, TEAM, result)
    p = payload(account)
    assert p["title"] == "Court Vision picked up Victor Wembanyama for Wemby's Team"
    assert p["body"] == "Added Victor Wembanyama, dropped Bench Guy on ESPN."
    assert p["kind"] == "scheduled_pickup" and "tag" not in p


def test_stream_lane_notice(account):
    NotificationService().send_stream_lane_notice(
        USER, TEAM, {"action": "paused", "reason": "auth_expired", "holder": {"name": "Bench Guy"}})
    p = payload(account)
    assert p["title"] == "Stream lane paused for Wemby's Team"
    assert p["body"].startswith("The lane paused: your ESPN connection has expired")


def test_late_scratch_suggested(account):
    result = {"outcome": "planned", "level": "notify", "player_name": "Victor Wembanyama", "verdict": "out",
              "moves": [{"player_id": 1, "name": "Victor Wembanyama", "role": "bench", "note": "OUT"},
                        {"player_id": 2, "name": "Bench Guy", "role": "start", "to_slot": "C"}]}
    NotificationService().send_late_scratch_result(USER, TEAM, result)
    p = payload(account)
    assert p["title"] == "Victor Wembanyama ruled out: a lineup swap for Wemby's Team"
    assert p["body"] == "Suggested: Bench Victor Wembanyama (OUT); Start Bench Guy at C"
    assert p["kind"] == "late_scratch" and p["tag"] == "lineup:7"


def test_daily_actions_lists_what_was_made(account):
    result = {"outcome": "applied", "ir_moves": [{"name": "Bench Guy", "to_slot": "IR"}],
              "adds": [{"player": {"name": "Victor Wembanyama", "team": "SAS"}, "verified": True}]}
    NotificationService().send_daily_actions_result(USER, TEAM, result)
    p = payload(account)
    assert p["title"] == "Court Vision moved Bench Guy to IR and picked up Victor Wembanyama for Wemby's Team"
    assert p["body"] == "Moved Bench Guy to IR; Picked up Victor Wembanyama (SAS) for an open roster spot"


def test_late_scratch_applied_but_unconfirmed_says_so(account):
    result = {"outcome": "applied", "level": "act", "player_name": "Victor Wembanyama", "verdict": "out",
              "verified": False,
              "moves": [{"player_id": 1, "name": "Victor Wembanyama", "role": "bench", "note": "OUT"},
                        {"player_id": 2, "name": "Bench Guy", "role": "start", "to_slot": "C"}]}
    NotificationService().send_late_scratch_result(USER, TEAM, result)
    p = payload(account)
    assert p["title"] == "Victor Wembanyama ruled out: Court Vision benched him for Wemby's Team"
    assert p["body"] == "Not yet confirmed by ESPN. Bench Victor Wembanyama (OUT); Start Bench Guy at C"


def test_late_scratch_write_that_may_have_gone_is_not_a_suggestion(account):
    result = {"outcome": "failed", "reason": "write_uncertain", "level": "act", "player_name": "Victor Wembanyama",
              "verdict": "out", "moves": [{"player_id": 1, "name": "Victor Wembanyama", "role": "bench"}]}
    NotificationService().send_late_scratch_result(USER, TEAM, result)
    assert payload(account)["body"] == "Tried on ESPN, not confirmed: Bench Victor Wembanyama"


def test_lineup_alert_after_auto_lineup_failed_says_why_first(account):
    NotificationService().send_lineup_alert(
        USER, TEAM, [START_WEMBY], [], "7:30 PM",
        extra_lines=["Auto-lineup could not apply these moves: ESPN sign-in expired",
                     "Reconnect ESPN in Account to let it apply them."])
    assert payload(account)["body"] == (
        "Auto-lineup could not apply these moves: ESPN sign-in expired. Reconnect ESPN in Account to let it "
        "apply them. Wemby's Team: Start Victor Wembanyama at C (vs LAL · 7:30 PM)")


def test_daily_actions_unconfirmed_add_leads_the_push(account):
    result = {"outcome": "applied", "ir_moves": [{"name": f"Hurt {n}", "to_slot": "IR"} for n in range(3)],
              "adds": [{"player": {"name": "Victor Wembanyama", "team": "SAS"}, "verified": False}]}
    NotificationService().send_daily_actions_result(USER, TEAM, result)
    body = payload(account)["body"]
    # The unconfirmed add is the fourth line made, past what the push lists: the lead still says it
    assert body.startswith("Not yet confirmed by ESPN. Moved Hurt 0 to IR") and body.endswith("and 1 more")
    assert "please check" not in body


def test_daily_actions_refused_says_why(account):
    NotificationService().send_daily_actions_result(USER, TEAM, {"outcome": "rejected", "reason": "ESPN said no"})
    assert payload(account)["body"].startswith("Your Daily actions are at Act, but ESPN didn't take the first move")


def test_send_message_opens_its_page(account):
    NotificationService().send_message(USER.email, "Dime paused itself on Wemby's Team",
                                       "Dime stopped acting on Wemby's Team: a reason.\n\n-- Court Vision",
                                       user_id=42, url="/account?v=automation", kind="dime_paused", team_id=7)
    p = payload(account)
    assert p == {"title": "Dime paused itself on Wemby's Team", "body": "Dime stopped acting on Wemby's Team: a reason.",
                 "url": "/account?v=automation", "kind": "dime_paused", "team_id": 7}
