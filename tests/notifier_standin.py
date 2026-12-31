"""The notification service in this repository's tests: the real client (services/clients/notifier_client.py), over a service that
keeps what it was asked to send. Each message is held to its contract; one that the service couldn't read raises."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, TypeAdapter
from typestry import notifier

from services.clients import notifier_client

PUBLIC_KEY = "BHnotTheRealKey"
_NOTIFICATION = TypeAdapter(notifier.Notification)


class NotifierStandIn:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.sent: list[notifier.Notification] = []
        self.off: set[str] = set()              # the kinds the user picked Off for
        self.not_taken: set[int] = set()        # the devices that no push reaches
        self.failures: list[Any] = []           # for the next calls: a status, or an exception; then it answers

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        failure = self.failures.pop(0) if self.failures else None
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return httpx.Response(failure, json={"status": failure, "title": "no"})
        if (request.method, request.url.path) == ("GET", notifier.PUSH_KEY.path):
            return httpx.Response(200, json={"public_key": PUBLIC_KEY})
        assert (request.method, request.url.path) == ("POST", notifier.SEND.path)
        message = _NOTIFICATION.validate_python(json.loads(request.content), strict=True)
        self.sent.append(message)
        off = message.get("kind") in self.off
        return httpx.Response(200, json={"off": off, "email": False,
                                         "devices": 0 if off or message.get("device_id") in self.not_taken else 1})


def stand_in(monkeypatch: pytest.MonkeyPatch) -> NotifierStandIn:
    """The client's service from here to the test's end."""
    standin = NotifierStandIn()
    monkeypatch.setattr(notifier_client.settings, "notifier_url", "http://notifier.railway.internal:8084")
    monkeypatch.setattr(notifier_client.settings, "notifier_token", SecretStr("notifier-secret"))
    monkeypatch.setattr(notifier_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(standin.answer)))
    monkeypatch.setattr(notifier_client, "_push_key", None)
    monkeypatch.setattr(notifier_client, "PAUSES_SECONDS", (0.0, 0.0))
    return standin
