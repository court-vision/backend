"""
Integration: push alerts (migration 0074) against the real schema.

The Account desk's push routes (api/v1/internal/notifications.py): the state a page reads, turning
push on in a browser (an account's first device switches Email to Both; the same browser again
replaces its row, whoever's it was; ten devices kept), turning it off, a test push, and the
delivery choice on the preferences routes. The notification service, which sends the test and keeps
the devices' rows true, stands in for itself (gofer's own tests run it against Postgres).
"""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from api.deps import get_db_user
from api.v1.internal import notifications as route
from cv_core.errors import BadRequestError, NotFoundError
from cv_core.db.models.notifications import NotificationPreference, PushSubscription
from cv_core.db.models.users import User
from schemas.notifications import NotificationPreferenceReq, PushDeviceReq, PushEndpointReq, PushTestReq
from services.clients.notifier_client import NotifierUnavailable
from tests.api.conftest import make_test_app
from tests.notifier_standin import PUBLIC_KEY, stand_in

pytestmark = [pytest.mark.integration]


def endpoint(n: int) -> str:
    return f"https://web.push.apple.com/device-{n}"


def device(n: int, label: str = "iPhone") -> PushDeviceReq:
    return PushDeviceReq(endpoint=endpoint(n), p256dh=f"key-{n}", auth=f"auth-{n}", label=label)


def _user(n: int) -> SimpleNamespace:
    row = User.create(email=f"push{n}@courtvision.dev", clerk_user_id=f"user_push_{n}", created_at=datetime.now(timezone.utc).replace(tzinfo=None))
    return SimpleNamespace(user_id=row.user_id, email=row.email)


def add(user, n: int, label: str = "iPhone"):
    return route.add_push_device.__wrapped__(device(n, label), user, PUBLIC_KEY).data


def prefs(user):
    return NotificationPreference.get_or_none(NotificationPreference.user == user.user_id)


@pytest.fixture
def notifier(integration_db, monkeypatch):
    return stand_in(monkeypatch)


# ---- the Account desk's routes ----


def test_without_a_notification_service_push_is_off(integration_db):
    user = _user(1)
    state = route.get_push.__wrapped__(user, None).data
    assert state.enabled is False and state.public_key is None and state.delivery == "email" and state.devices == []
    with pytest.raises(BadRequestError) as refused:
        route.add_push_device.__wrapped__(device(1), user, None)
    assert refused.value.error_code == "PUSH_OFF"


def test_the_first_device_switches_an_account_without_preferences_to_both(notifier):
    user = _user(1)
    state = add(user, 1)
    assert state.enabled is True and state.public_key == PUBLIC_KEY
    assert state.delivery == "both"
    assert [(d.endpoint, d.label) for d in state.devices] == [(endpoint(1), "iPhone")]
    row = prefs(user)
    # The row it made reads as no row did: lineup alerts off, the levels at off
    assert row.delivery == "both" and row.lineup_alerts_enabled is False
    assert row.late_scratch_level == "off" and row.daily_actions_level == "off" and row.auto_lineup_enabled is False


def test_the_first_device_switches_email_to_both_and_a_later_choice_stands(notifier):
    user = _user(1)
    NotificationPreference.create(user=user.user_id, lineup_alerts_enabled=True)
    assert add(user, 1).delivery == "both"
    assert prefs(user).lineup_alerts_enabled is True  # untouched
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="email"), user))
    assert add(user, 2, "Chrome on Mac").delivery == "email"  # not the first device: the choice stands
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="push"), user))
    assert prefs(user).delivery == "push"


def test_a_choice_of_email_stands_after_every_device_goes_and_one_comes_back(notifier):
    user = _user(1)
    add(user, 1)
    asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="email"), user))
    route.remove_push_device.__wrapped__(PushEndpointReq(endpoint=endpoint(1)), user, PUBLIC_KEY)
    assert add(user, 1).delivery == "email"  # the account picked: a device never overrides that


def test_preferences_saved_without_a_delivery_leave_it_unpicked(notifier):
    user = _user(1)
    asyncio.run(route.update_preferences(NotificationPreferenceReq(alert_minutes_before=60), user))
    assert prefs(user).delivery is None and route.get_preferences.__wrapped__(user).data.delivery == "email"
    assert add(user, 1).delivery == "both"


def test_preferences_carry_the_delivery_and_leaving_it_out_keeps_it(notifier):
    user = _user(1)
    assert route.get_preferences.__wrapped__(user).data.delivery == "email"
    assert asyncio.run(route.update_preferences(NotificationPreferenceReq(delivery="push"), user)).data.delivery == "push"
    kept = asyncio.run(route.update_preferences(NotificationPreferenceReq(alert_minutes_before=60), user)).data
    assert kept.delivery == "push" and kept.alert_minutes_before == 60
    assert route.get_preferences.__wrapped__(user).data.delivery == "push"


def test_the_same_browser_again_replaces_its_row_whoever_had_it(notifier):
    first, second = _user(1), _user(2)
    add(first, 1)
    route.add_push_device.__wrapped__(
        PushDeviceReq(endpoint=endpoint(1), p256dh="new-key", auth="new-auth", label=None), first, PUBLIC_KEY)
    rows = list(PushSubscription.select())
    assert len(rows) == 1 and rows[0].p256dh == "new-key" and rows[0].label == "iPhone"  # its label kept
    state = add(second, 1, "Shared iPad")
    assert [d.label for d in state.devices] == ["Shared iPad"]
    assert route.get_push.__wrapped__(first, PUBLIC_KEY).data.devices == []
    assert PushSubscription.select().count() == 1


def test_a_browser_taken_over_brings_none_of_the_old_account_along(notifier):
    first, second = _user(1), _user(2)
    add(first, 1, "James's iPhone")
    PushSubscription.update(last_sent_at=datetime(2026, 12, 15, 9, 0)).execute()
    state = route.add_push_device.__wrapped__(
        PushDeviceReq(endpoint=endpoint(1), p256dh="k", auth="a", label=None), second, PUBLIC_KEY).data
    assert [(d.label, d.last_sent_at) for d in state.devices] == [(None, None)]


def test_an_account_keeps_its_ten_newest_devices(notifier):
    user = _user(1)
    for n in range(1, 12):
        add(user, n)
    endpoints = [d.endpoint for d in route.get_push.__wrapped__(user, PUBLIC_KEY).data.devices]
    assert endpoints == [endpoint(n) for n in range(2, 12)]


def test_a_browser_taken_over_at_the_cap_is_kept_over_the_oldest(notifier):
    user, other = _user(1), _user(2)
    add(other, 99)  # the oldest row of all, another account's
    for n in range(1, 11):
        add(user, n)
    add(user, 99)  # the same browser, now this account's: its old row id must not cost it its place
    endpoints = {d.endpoint for d in route.get_push.__wrapped__(user, PUBLIC_KEY).data.devices}
    assert endpoint(99) in endpoints and endpoint(1) not in endpoints and len(endpoints) == 10


def test_only_a_push_service_endpoint_is_taken(notifier):
    user = _user(1)
    with pytest.raises(BadRequestError) as refused:
        route.add_push_device.__wrapped__(
            PushDeviceReq(endpoint="https://10.0.0.5/hook", p256dh="k", auth="a"), user, PUBLIC_KEY)
    assert refused.value.error_code == "PUSH_ENDPOINT"
    assert PushSubscription.select().count() == 0


def test_turning_one_device_off_leaves_the_rest_and_the_choice(notifier):
    user, other = _user(1), _user(2)
    add(user, 1)
    add(user, 2)
    add(other, 3)
    # Another account's endpoint is not this account's to remove
    route.remove_push_device.__wrapped__(PushEndpointReq(endpoint=endpoint(3)), user, PUBLIC_KEY)
    state = route.remove_push_device.__wrapped__(PushEndpointReq(endpoint=endpoint(1)), user, PUBLIC_KEY).data
    assert [d.endpoint for d in state.devices] == [endpoint(2)] and state.delivery == "both"
    assert PushSubscription.select().where(PushSubscription.endpoint == endpoint(3)).exists()


def test_turning_a_device_off_works_while_the_notification_service_is_down(notifier):
    user = _user(1)
    add(user, 1)
    notifier.failures = [httpx.ConnectError("refused")] * 2
    app = make_test_app()
    app.dependency_overrides[get_db_user] = lambda: user
    try:
        with TestClient(app) as client:
            assert client.get("/v1/internal/notifications/push").status_code == 503
            gone = client.post("/v1/internal/notifications/push/devices/remove", json={"endpoint": endpoint(1)})
    finally:
        app.dependency_overrides.clear()
    assert gone.status_code == 200, gone.text
    # Push is still a thing here, only its key is missing for now
    assert gone.json()["data"] == {"enabled": True, "public_key": None, "delivery": "both", "devices": []}
    assert PushSubscription.select().count() == 0


def test_a_test_push_is_tried_on_each_device_and_a_gone_one_is_told_from_a_failed_one(notifier, monkeypatch):
    user = _user(1)
    ids = {d.endpoint: d.id for d in [add(user, n) for n in (1, 2, 3)][-1].devices}
    notifier.not_taken = {ids[endpoint(2)], ids[endpoint(3)]}
    real = route.try_device

    async def drops_the_gone(user_id, device_id):
        took = await real(user_id, device_id)
        if device_id == ids[endpoint(2)]:       # as the notification service does when the push service says so
            PushSubscription.delete().where(PushSubscription.id == device_id).execute()
        return took
    monkeypatch.setattr(route, "try_device", drops_the_gone)

    answer = asyncio.run(route.test_push(PushTestReq(), user, PUBLIC_KEY)).data
    assert (answer.sent, answer.failed, answer.gone) == (1, 1, 1)
    assert [d.endpoint for d in answer.devices] == [endpoint(1), endpoint(3)]
    assert {(m["user_id"], m["device_id"], m["by"], m["url"]) for m in notifier.sent} == {
        (user.user_id, device_id, "push", "/home") for device_id in ids.values()}

    one = asyncio.run(route.test_push(PushTestReq(endpoint=endpoint(1)), user, PUBLIC_KEY)).data
    assert one.sent == 1 and notifier.sent[-1]["device_id"] == ids[endpoint(1)]
    with pytest.raises(NotFoundError):
        asyncio.run(route.test_push(PushTestReq(endpoint=endpoint(2)), user, PUBLIC_KEY))
    with pytest.raises(NotFoundError):      # another account's device isn't this one's to try
        asyncio.run(route.test_push(PushTestReq(endpoint=endpoint(1)), _user(2), PUBLIC_KEY))


def test_a_device_the_notification_service_had_no_answer_for_failed_and_the_rest_got_theirs(notifier):
    user = _user(1)
    add(user, 1)
    add(user, 2)
    notifier.failures = [503]
    answer = asyncio.run(route.test_push(PushTestReq(), user, PUBLIC_KEY)).data
    assert (answer.sent, answer.failed, answer.gone, len(answer.devices)) == (1, 1, 0, 2)

    notifier.failures = [503, httpx.ConnectError("refused")]
    with pytest.raises(NotifierUnavailable):        # no device was tried at all
        asyncio.run(route.test_push(PushTestReq(), user, PUBLIC_KEY))
