"""The Anthropic client, built on first use so an app without a key still boots."""

from __future__ import annotations

from typing import Optional

from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient  # noqa: TID251 Anthropic's client

from cv_core.errors import ServiceUnavailableError
from core.http_phases import phase_hooks
from core.settings import settings

_client: Optional[AsyncAnthropic] = None


def get_client() -> AsyncAnthropic:
    global _client
    if _client is None:
        if settings.anthropic_api_key is None:
            raise ServiceUnavailableError("AI_DISABLED", "The assistant is turned off")
        # One retry: the caller's own deadline (a turn's timeout) is the real
        # bound, and a second retry would mostly spend it waiting.
        _client = AsyncAnthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            timeout=60.0,
            max_retries=1,
            # The SDK's own client and defaults, with each call's phases on the wire
            # timed for the Latency page (a streamed reply's receive is Claude writing).
            http_client=DefaultAsyncHttpxClient(event_hooks=phase_hooks()),
        )
    return _client
