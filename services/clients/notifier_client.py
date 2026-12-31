"""
The notification service (`notifier`, in the repo gofer), which sends every push and email. The backend says who a message
is for and what it says; the other finds the user's devices, address and own pick of how to hear it.

- `alert`: one of the users' alerts, whose words are cv_core.notifications'. It is asked for again when it couldn't go out.
- `push_key` and `try_device`: what turning push on and testing it in a browser take (api/v1/internal/notifications.py).

Without a NOTIFIER_URL nothing is sent and push can't be turned on, which is how a development environment runs.
"""

from __future__ import annotations

import asyncio
from typing import Optional, Sequence
from uuid import uuid4

import httpx  # noqa: TID251 the notifier's client
from typestry import Route, notifier

from core.request_timing import OTHER_HTTP
from core.settings import settings
from core.tracing import timed, trace_headers
from cv_core.errors import ServiceUnavailableError
from cv_core.logging import get_correlation_id, get_logger
from cv_core.notifications import URL_TEAM, Alert, NotificationResult

log = get_logger("notifier")

SERVICE = "backend/"            # starts every key: all who use the notification service share them
CONNECT_SECONDS = 5.0
ALERT_SECONDS = 40.0            # it takes 35 at its slowest
WAITED_ON_SECONDS = 12.0        # with somebody at the page, which gives up on us after 15
# Before each further try of an alert that couldn't go out: it leaves trying again to whoever asks. The same key arrives once,
# so a try too many reaches nobody twice
PAUSES_SECONDS = (1.0, 3.0)
WORTH_ANOTHER_TRY = (502, 503, 504)

_client: Optional[httpx.AsyncClient] = None
_push_key: Optional[str] = None


class NotifierUnavailable(ServiceUnavailableError):
    error_code = "NOTIFIER_UNAVAILABLE"
    default_message = "Push alerts couldn't be reached. Try again in a minute."


class NoAnswer(Exception):
    """Why a call has no answer, in a few words for the log."""

    def __init__(self, reason: str, *, another_try: bool = False):
        super().__init__(reason)
        self.another_try = another_try


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient()
    return _client


async def _ask[Answers](route: Route[notifier.Notification, Answers] | Route[None, Answers],
                        message: Optional[notifier.Notification], seconds: float) -> Answers:
    """The answer to one call. Raises NoAnswer."""
    headers = {"Accept": "application/json"}
    if settings.notifier_token:
        headers["Authorization"] = f"Bearer {settings.notifier_token.get_secret_value()}"
    if correlation_id := get_correlation_id():
        headers["X-Correlation-ID"] = correlation_id
    url = f"{(settings.notifier_url or '').rstrip('/')}{route.path}"
    try:
        with timed(OTHER_HTTP, f"{route.method} notifier {route.path}"):
            resp = await _http().request(route.method, url, json=message, headers=trace_headers(headers),
                                         timeout=httpx.Timeout(seconds, connect=CONNECT_SECONDS))
    except httpx.HTTPError as exc:
        # One that ran out of time may still be sending
        still_at_it = isinstance(exc, httpx.TimeoutException) and not isinstance(exc, httpx.ConnectTimeout)
        raise NoAnswer(f"{type(exc).__name__}: {exc}", another_try=not still_at_it) from exc
    if resp.status_code != 200:
        raise NoAnswer(f"{resp.status_code}: {resp.text.strip()[:300]}", another_try=resp.status_code in WORTH_ANOTHER_TRY)
    try:
        return route.read(resp.content)
    except ValueError as exc:
        raise NoAnswer(f"not an answer: {str(exc)[:300]}") from exc


async def _send(message: notifier.Notification, *, seconds: float, pauses: Sequence[float] = ()) -> notifier.Sent:
    for pause in pauses:
        try:
            return await _ask(notifier.SEND, message, seconds)
        except NoAnswer as none:
            if not none.another_try:
                raise
            log.info("notifier_asked_again", key=message["key"], error=str(none), after_seconds=pause)
        await asyncio.sleep(pause)  # noqa: TID251 before asking the notifier again
    return await _ask(notifier.SEND, message, seconds)


async def alert(user_id: int, key: str, about: Alert) -> NotificationResult:
    """Send a user's alert the way they picked for its kind. `key` names this one alert: asked for twice within a day, it
    arrives once. Never raises."""
    key = SERVICE + key
    what = {"key": key, "user_id": user_id, "team_id": about["team_id"], "kind": about["kind"]}
    if not settings.notifier_url:
        log.warning("alert_not_sent", error="no notification service", **what)
        return NotificationResult(False, error="no notification service is set (NOTIFIER_URL)")
    message: notifier.Notification = {**about, "user_id": user_id, "key": key, "by": "pick"}
    try:
        sent = await _send(message, seconds=ALERT_SECONDS, pauses=PAUSES_SECONDS)
    except NoAnswer as none:
        log.error("alert_not_sent", error=str(none), **what)
        return NotificationResult(False, error=str(none))
    log.info("alert_sent", devices=sent["devices"], email=sent["email"], off=sent["off"], **what)
    return NotificationResult(True, muted=sent["off"])


async def push_key() -> Optional[str]:
    """The key a browser subscribes to pushes with (its applicationServerKey), or None where nothing can be sent. Kept once
    read: every device's subscription is tied to it, so it doesn't change. Raises NotifierUnavailable."""
    global _push_key
    if not settings.notifier_url:
        return None
    if _push_key is None:
        try:
            _push_key = (await _ask(notifier.PUSH_KEY, None, WAITED_ON_SECONDS))["public_key"]
        except NoAnswer as none:
            log.error("push_key_unread", error=str(none))
            raise NotifierUnavailable() from none
    return _push_key


async def push_key_if_read() -> Optional[str]:
    """`push_key` for what doesn't rest on it, such as turning push off: None too while the notification service can't be
    reached. `can_send` tells the two apart."""
    try:
        return await push_key()
    except NotifierUnavailable:
        return None


def can_send() -> bool:
    return bool(settings.notifier_url)


async def try_device(user_id: int, device_id: int) -> bool:
    """Whether the device took a test push. One that its push service says is gone is dropped by the notification service,
    as an alert would drop it. Raises NotifierUnavailable."""
    message: notifier.Notification = {
        "user_id": user_id, "device_id": device_id, "key": f"{SERVICE}test/{device_id}/{uuid4()}", "tag": "test",
        "by": "push", "title": "Court Vision", "body": "Push alerts are on for this device.", "url": URL_TEAM}
    try:
        return (await _send(message, seconds=WAITED_ON_SECONDS))["devices"] > 0
    except NoAnswer as none:
        log.error("device_not_tried", user_id=user_id, device_id=device_id, error=str(none))
        raise NotifierUnavailable() from none
