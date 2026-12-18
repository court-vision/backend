"""
NotificationService and push (migration 0074), without a database: what each alert's push says
(title, a line of body, the page a tap opens, its tag), and the delivery modes over a faked account
(its choice and devices) and a faked push service. Without a VAPID key nothing is read and every
alert only emails, as before push. The rows' bookkeeping against Postgres is
tests/integration/test_push_devices_integration.py.
"""

import json
from types import SimpleNamespace

import pytest
from cv_core.web_push import PushOutcome
from pydantic import SecretStr

from services import notification_service
from services.notification_service import NotificationResult, NotificationService

USER = SimpleNamespace(user_id=42, email="owner@courtvision.dev")
TEAM = SimpleNamespace(team_id=7, league_info=json.dumps({"team_name": "Wemby's Team"}))
DEVICES = [SimpleNamespace(id=1, user_id=42, endpoint="https://web.push.apple.com/a", p256dh="k", auth="a"),
           SimpleNamespace(id=2, user_id=42, endpoint="https://fcm.googleapis.com/fcm/send/b", p256dh="k", auth="a")]

START_WEMBY = {"player_id": 1, "name": "Victor Wembanyama", "role": "start", "to_slot": "C", "note": "vs LAL · 7:30 PM"}
BENCH = {"player_id": 2, "name": "Bench Guy", "role": "bench", "note": "no game today"}


@pytest.fixture
def account(monkeypatch):
    """A keyed service, the account's choice and devices, the push service's answers, the emails."""
    state = SimpleNamespace(mode="both", devices=list(DEVICES), answers={}, pushed=[], emails=[], recorded=[],
                            email_ok=True)
    monkeypatch.setattr(notification_service.settings, "vapid_private_key", SecretStr("key"), raising=False)

    real_targets = NotificationService._push_targets

    def targets(self, user_id):
        if user_id is None:
            return real_targets(self, user_id)  # answers without the database
        return (state.mode, state.devices) if state.mode != "email" else ("email", [])

    def push(endpoint, p256dh, auth, payload, *, private_key, subject, **kw):
        assert private_key == "key"
        state.pushed.append((endpoint, payload))
        return state.answers.get(endpoint, PushOutcome(ok=True, status=201))

    def email(self, to, subject, body):
        state.emails.append((to, subject, body))
        return NotificationResult(success=state.email_ok, message_id="m1" if state.email_ok else None,
                                  error=None if state.email_ok else "resend down")

    monkeypatch.setattr(NotificationService, "_push_targets", targets)
    monkeypatch.setattr(NotificationService, "_record_pushes", lambda self, d, o: state.recorded.append(o))
    monkeypatch.setattr(NotificationService, "_send_email", email)
    monkeypatch.setattr(notification_service, "send_push", push)
    return state


def payload(state):
    return state.pushed[0][1]


# ---- delivery ----


def test_without_a_key_nothing_is_read_and_it_emails(monkeypatch):
    monkeypatch.setattr(notification_service.settings, "vapid_private_key", None, raising=False)
    sent = []
    monkeypatch.setattr(NotificationService, "_send_email",
                        lambda self, to, s, b: sent.append(to) or NotificationResult(success=True))
    monkeypatch.setattr(notification_service, "_db", lambda: pytest.fail("the database was read"))
    result = NotificationService().send_lineup_alert(USER, TEAM, [START_WEMBY], [], "7:30 PM")
    assert result.success and result.pushed == 0 and sent == [USER.email]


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
    monkeypatch.setattr(notification_service, "_db", lambda: pytest.fail("the database was read"))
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
