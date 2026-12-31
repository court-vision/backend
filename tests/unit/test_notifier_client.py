"""services/clients/notifier_client.py: an alert goes out by the user's own pick under our own name for it, what goes wrong is said and
never raised, and the push key and a device's test are one call each."""

import asyncio

import httpx
import pytest
from structlog.testing import capture_logs

from cv_core.notifications import Alert, NotificationResult
from services.clients import notifier_client
from tests.notifier_standin import PUBLIC_KEY, stand_in

pytestmark = pytest.mark.unit

ALERT: Alert = {"kind": "stream_lane", "team_id": 21, "title": "Stream lane paused for Minomjep", "line": "The lane paused",
                "body": "Team: Minomjep", "url": "/home", "tag": ""}


@pytest.fixture
def notifier(monkeypatch):
    return stand_in(monkeypatch)


def send() -> NotificationResult:
    return asyncio.run(notifier_client.alert(11, "lane/7/a", ALERT))


def test_an_alert_goes_the_way_its_user_picked(notifier):
    assert send() == NotificationResult(True)
    assert notifier.sent == [{**ALERT, "user_id": 11, "key": "backend/lane/7/a", "by": "pick"}]
    assert notifier.requests[0].headers["Authorization"] == "Bearer notifier-secret"


def test_one_that_was_picked_off_is_muted(notifier):
    notifier.off = {"stream_lane"}
    assert send() == NotificationResult(True, muted=True)


@pytest.mark.parametrize("failure", [502, 503, httpx.ConnectError("refused"), httpx.ConnectTimeout("nobody there"),
                                     httpx.ReadError("reset")])
def test_one_that_could_not_go_out_is_asked_for_again_by_the_same_name(notifier, failure):
    notifier.failures = [failure, failure]
    assert send() == NotificationResult(True)
    assert len(notifier.requests) == 3 and len({r.content for r in notifier.requests}) == 1


def test_after_three_tries_it_says_what_went_wrong(notifier):
    notifier.failures = [502, 502, 502]
    with capture_logs() as logs:
        result = send()
    assert not result.success and str(result.error).startswith("502: ")
    assert [(e["event"], e["log_level"]) for e in logs] == [("notifier_asked_again", "info")] * 2 + [("alert_not_sent", "error")]
    assert "notifier-secret" not in str(logs)


@pytest.mark.parametrize("failure, error", [(422, "422: "), (httpx.ReadTimeout("no answer yet"), "ReadTimeout: ")])
def test_what_another_try_would_not_help_is_asked_once(notifier, failure, error):
    notifier.failures = [failure]
    result = send()
    assert len(notifier.requests) == 1 and not result.success and str(result.error).startswith(error)


def test_an_answer_that_is_not_the_services_is_a_failure(monkeypatch, notifier):
    page = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>"))
    monkeypatch.setattr(notifier_client, "_client", httpx.AsyncClient(transport=page))
    assert "not an answer" in str(send().error)


def test_without_a_notification_service_nothing_goes_and_push_is_off(monkeypatch, notifier):
    monkeypatch.setattr(notifier_client.settings, "notifier_url", None)
    result = send()
    assert not result.success and "NOTIFIER_URL" in str(result.error)
    assert asyncio.run(notifier_client.push_key()) is None
    assert notifier.requests == []


def test_the_push_key_is_read_once_and_a_failure_is_not_kept(notifier):
    notifier.failures = [503]
    with pytest.raises(notifier_client.NotifierUnavailable) as away:
        asyncio.run(notifier_client.push_key())
    assert (away.value.status_code, away.value.error_code) == (503, "NOTIFIER_UNAVAILABLE")
    assert [asyncio.run(notifier_client.push_key()) for _ in range(2)] == [PUBLIC_KEY, PUBLIC_KEY]
    assert [r.url.path for r in notifier.requests] == ["/v1/push-key"] * 2


def test_a_device_is_tried_by_push_alone_and_every_time(notifier):
    notifier.not_taken = {4}
    assert asyncio.run(notifier_client.try_device(11, 3)) and asyncio.run(notifier_client.try_device(11, 3))
    assert not asyncio.run(notifier_client.try_device(11, 4))
    first, again, _ = notifier.sent
    assert (first["user_id"], first["device_id"], first["by"], first["tag"]) == (11, 3, "push", "test")
    assert first["key"].startswith("backend/test/3/") and first["key"] != again["key"]      # each press is a push of its own
    notifier.failures = [503]
    with pytest.raises(notifier_client.NotifierUnavailable):
        asyncio.run(notifier_client.try_device(11, 3))
