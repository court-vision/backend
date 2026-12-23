"""
Integration: push alerts (migration 0074) against the real schema.

The Account desk's push routes (api/v1/internal/notifications.py): the state a page reads, turning
push on in a browser (an account's first device switches Email to Both; the same browser again
replaces its row, whoever's it was; ten devices kept), turning it off, a test push, and the
delivery choice on the preferences routes. Then NotificationService sending an alert the way the
account chose, keeping the rows true: a gone device dropped, one that took the push stamped, one
that failed counted. Only the push service's answer is faked (send_push, as the sender in cv_core.notifications calls it).
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from cv_core import notifications as sender
from cv_core.web_push import PushOutcome, generate_vapid_keys
from pydantic import SecretStr

from api.v1.internal import notifications as route
from cv_core.errors import BadRequestError, NotFoundError
from core.settings import settings
from cv_core.db.models.notifications import NotificationPreference, PushSubscription
from cv_core.db.models.users import User
from schemas.notifications import NotificationPreferenceReq, PushDeviceReq, PushEndpointReq, PushTestReq
from services import notification_service
from services.notification_service import NotificationService

pytestmark = [pytest.mark.integration]

PRIVATE, PUBLIC = generate_vapid_keys()


def endpoint(n: int) -> str:
    return f"https://web.push.apple.com/device-{n}"


def device(n: int, label: str = "iPhone") -> PushDeviceReq:
    return PushDeviceReq(endpoint=endpoint(n), p256dh=f"key-{n}", auth=f"auth-{n}", label=label)


def _user(n: int) -> SimpleNamespace:
    row = User.create(email=f"push{n}@courtvision.dev", clerk_user_id=f"user_push_{n}", created_at=datetime.now(timezone.utc).replace(tzinfo=None))
    return SimpleNamespace(user_id=row.user_id, email=row.email)


def add(user, n: int, label: str = "iPhone"):
    return route.add_push_device.__wrapped__(device(n, label), user).data


def prefs(user):
    return NotificationPreference.get_or_none(NotificationPreference.user == user.user_id)


@pytest.fixture
def keyed(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "vapid_private_key", SecretStr(PRIVATE))


@pytest.fixture
def pushes(monkeypatch):
    """The push service's answer per endpoint (ok unless told otherwise), and what was posted."""
    answers: dict[str, PushOutcome] = {}
    sent: list[tuple[str, dict]] = []

    def fake(ep, p256dh, auth, payload, *, private_key, subject, **kw):
        assert private_key == PRIVATE and subject == settings.vapid_subject
        sent.append((ep, payload))
        return answers.get(ep, PushOutcome(ok=True, status=201))

    monkeypatch.setattr(sender, "send_push", fake)
    return SimpleNamespace(answers=answers, sent=sent)


@pytest.fixture
def emails(monkeypatch):
    sent: list[tuple[str, str]] = []

    def fake(self, to, subject, body):
        sent.append((to, subject))
        return notification_service.NotificationResult(success=True, message_id="m1")

    monkeypatch.setattr(NotificationService, "_send_email", fake)
    return sent


# ---- the Account desk's routes ----


def test_without_a_key_push_is_off(integration_db, monkeypatch):
    monkeypatch.setattr(settings, "vapid_private_key", None)
    user = _user(1)
    state = route.get_push.__wrapped__(user).data
    assert state.enabled is False and state.public_key is None and state.delivery == "email" and state.devices == []
    with pytest.raises(BadRequestError) as refused:
        route.add_push_device.__wrapped__(device(1), user)
    assert refused.value.error_code == "PUSH_OFF"


def test_the_first_device_switches_an_account_without_preferences_to_both(keyed):
    user = _user(1)
    state = add(user, 1)
    assert state.enabled is True and state.public_key == PUBLIC
    assert state.delivery == "both"
    assert [(d.endpoint, d.label) for d in state.devices] == [(endpoint(1), "iPhone")]
    row = prefs(user)
    # The row it made reads as no row did: lineup alerts off, the levels at off
    assert row.delivery == "both" and row.lineup_alerts_enabled is False
    assert row.late_scratch_level == "off" and row.daily_actions_level == "off" and row.auto_lineup_enabled is False


def test_the_first_device_switches_email_to_both_and_a_later_choice_stands(keyed):
    user = _user(1)
    NotificationPreference.create(user=user.user_id, lineup_alerts_enabled=True)
    assert add(user, 1).delivery == "both"
    assert prefs(user).lineup_alerts_enabled is True  # untouched
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="email"), user))
    assert add(user, 2, "Chrome on Mac").delivery == "email"  # not the first device: the choice stands
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="push"), user))
    assert prefs(user).delivery == "push"


def test_a_choice_of_email_stands_after_every_device_goes_and_one_comes_back(keyed):
    user = _user(1)
    add(user, 1)
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="email"), user))
    route.remove_push_device.__wrapped__(PushEndpointReq(endpoint=endpoint(1)), user)
    assert add(user, 1).delivery == "email"  # the account picked: a device never overrides that


def test_preferences_saved_without_a_delivery_leave_it_unpicked(keyed):
    user = _user(1)
    asyncio.run(route.update_preferences(NotificationPreferenceReq(alert_minutes_before=60), user))
    assert prefs(user).delivery is None and route.get_preferences.__wrapped__(user).data.delivery == "email"
    assert add(user, 1).delivery == "both"


def test_preferences_carry_the_delivery_and_leaving_it_out_keeps_it(keyed):
    user = _user(1)
    assert route.get_preferences.__wrapped__(user).data.delivery == "email"
    assert asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="push"), user)).data.delivery == "push"
    kept = asyncio.run(route.update_preferences(NotificationPreferenceReq(alert_minutes_before=60), user)).data
    assert kept.delivery == "push" and kept.alert_minutes_before == 60
    assert route.get_preferences.__wrapped__(user).data.delivery == "push"


def test_the_same_browser_again_replaces_its_row_whoever_had_it(keyed):
    first, second = _user(1), _user(2)
    add(first, 1)
    route.add_push_device.__wrapped__(
        PushDeviceReq(endpoint=endpoint(1), p256dh="new-key", auth="new-auth", label=None), first)
    rows = list(PushSubscription.select())
    assert len(rows) == 1 and rows[0].p256dh == "new-key" and rows[0].label == "iPhone"  # its label kept
    state = add(second, 1, "Shared iPad")
    assert [d.label for d in state.devices] == ["Shared iPad"]
    assert route.get_push.__wrapped__(first).data.devices == []
    assert PushSubscription.select().count() == 1


def test_a_browser_taken_over_brings_none_of_the_old_account_along(keyed):
    first, second = _user(1), _user(2)
    add(first, 1, "James's iPhone")
    PushSubscription.update(last_sent_at=datetime(2026, 12, 15, 9, 0)).execute()
    state = route.add_push_device.__wrapped__(
        PushDeviceReq(endpoint=endpoint(1), p256dh="k", auth="a", label=None), second).data
    assert [(d.label, d.last_sent_at) for d in state.devices] == [(None, None)]


def test_an_answer_for_an_older_enrollment_leaves_the_new_one_alone(keyed):
    first, second = _user(1), _user(2)
    add(first, 1)
    sent_to = PushSubscription.get()  # the row as an alert read it
    route.add_push_device.__wrapped__(
        PushDeviceReq(endpoint=endpoint(1), p256dh="new-key", auth="a", label="iPad"), second)
    NotificationService()._record_pushes([sent_to], [PushOutcome(ok=False, status=410, gone=True)])
    row = PushSubscription.get()
    assert row.user_id == second.user_id and row.p256dh == "new-key"


def test_an_account_keeps_its_ten_newest_devices(keyed):
    user = _user(1)
    for n in range(1, 12):
        add(user, n)
    endpoints = [d.endpoint for d in route.get_push.__wrapped__(user).data.devices]
    assert endpoints == [endpoint(n) for n in range(2, 12)]


def test_a_browser_taken_over_at_the_cap_is_kept_over_the_oldest(keyed):
    user, other = _user(1), _user(2)
    add(other, 99)  # the oldest row of all, another account's
    for n in range(1, 11):
        add(user, n)
    add(user, 99)  # the same browser, now this account's: its old row id must not cost it its place
    endpoints = {d.endpoint for d in route.get_push.__wrapped__(user).data.devices}
    assert endpoint(99) in endpoints and endpoint(1) not in endpoints and len(endpoints) == 10


def test_only_a_push_service_endpoint_is_taken(keyed):
    user = _user(1)
    with pytest.raises(BadRequestError) as refused:
        route.add_push_device.__wrapped__(
            PushDeviceReq(endpoint="https://10.0.0.5/hook", p256dh="k", auth="a"), user)
    assert refused.value.error_code == "PUSH_ENDPOINT"
    assert PushSubscription.select().count() == 0


def test_turning_one_device_off_leaves_the_rest_and_the_choice(keyed):
    user, other = _user(1), _user(2)
    add(user, 1)
    add(user, 2)
    add(other, 3)
    # Another account's endpoint is not this account's to remove
    route.remove_push_device.__wrapped__(PushEndpointReq(endpoint=endpoint(3)), user)
    state = route.remove_push_device.__wrapped__(PushEndpointReq(endpoint=endpoint(1)), user).data
    assert [d.endpoint for d in state.devices] == [endpoint(2)] and state.delivery == "both"
    assert PushSubscription.select().where(PushSubscription.endpoint == endpoint(3)).exists()


def test_a_test_push_reaches_the_devices_and_drops_a_gone_one(keyed, pushes):
    user = _user(1)
    add(user, 1)
    add(user, 2)
    pushes.answers[endpoint(2)] = PushOutcome(ok=False, status=410, gone=True, error="Gone")
    answer = asyncio.run(route.test_push(PushTestReq(), user)).data
    assert (answer.sent, answer.failed, answer.gone) == (1, 0, 1)
    assert [d.endpoint for d in answer.devices] == [endpoint(1)]
    assert all(payload["kind"] == "test" and payload["url"] == "/home" for _, payload in pushes.sent)
    one = asyncio.run(route.test_push(PushTestReq(endpoint=endpoint(1)), user)).data
    assert one.sent == 1 and [ep for ep, _ in pushes.sent][-1] == endpoint(1)
    with pytest.raises(NotFoundError):
        asyncio.run(route.test_push(PushTestReq(endpoint=endpoint(2)), user))


# ---- an alert sent the way the account chose ----


def _alert(user):
    return NotificationService().send_message(user.email, "Dime paused itself on Wemby's Team",
                                              "Dime stopped acting on Wemby's Team: a reason.\n\n-- Court Vision",
                                              user_id=user.user_id, url="/account?v=automation", kind="dime_paused")


def test_both_emails_and_pushes_and_keeps_the_rows_true(keyed, pushes, emails):
    user = _user(1)
    for n in (1, 2, 3):
        add(user, n)
    PushSubscription.update(failures=2, last_error="earlier").where(PushSubscription.endpoint == endpoint(1)).execute()
    pushes.answers[endpoint(2)] = PushOutcome(ok=False, status=404, gone=True, error="Not Found")
    pushes.answers[endpoint(3)] = PushOutcome(ok=False, status=429, error="Too Many Requests")

    result = _alert(user)

    assert result.success is True and result.pushed == 1 and result.message_id == "m1"
    assert emails == [(user.email, "Dime paused itself on Wemby's Team")]
    title, payload = pushes.sent[0][1]["title"], pushes.sent[0][1]
    assert title == "Dime paused itself on Wemby's Team" and payload["url"] == "/account?v=automation"
    assert payload["body"] == "Dime stopped acting on Wemby's Team: a reason."
    rows = {row.endpoint: row for row in PushSubscription.select()}
    assert set(rows) == {endpoint(1), endpoint(3)}  # the gone one dropped
    assert rows[endpoint(1)].failures == 0 and rows[endpoint(1)].last_error is None
    assert rows[endpoint(1)].last_sent_at is not None
    assert rows[endpoint(3)].failures == 1 and rows[endpoint(3)].last_error == "Too Many Requests"
    assert rows[endpoint(3)].last_sent_at is None


def test_push_alone_skips_the_email_and_falls_back_when_no_push_goes(keyed, pushes, emails):
    user = _user(1)
    add(user, 1)
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="push"), user))
    assert _alert(user).pushed == 1 and emails == []
    pushes.answers[endpoint(1)] = PushOutcome(ok=False, status=500, error="push service down")
    fallen = _alert(user)
    assert fallen.success is True and fallen.pushed == 0 and len(emails) == 1
    PushSubscription.delete().execute()
    assert _alert(user).pushed == 0 and len(emails) == 2  # no device left: email


def test_an_account_on_email_is_never_pushed(keyed, pushes, emails):
    user = _user(1)
    add(user, 1)
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="email"), user))
    assert _alert(user).pushed == 0 and pushes.sent == [] and len(emails) == 1
