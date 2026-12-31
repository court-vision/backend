"""
What every model call of ours shares: the Messages API call with the SDK's
errors on the app's taxonomy, one request's meters, the blocks to carry
forward after a fallback, and the metric of how it went. The agent's turn
(agent.py) and the analyst (analyst.py) build their own loops on these.

Refusals: Claude's safety classifiers can decline a request. The
server-side `fallbacks="default"` option re-serves a declined request on
Anthropic's recommended fallback model inside the same call. A refusal that
still comes back means the whole chain declined.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import anthropic
from metrics_client import in_a_row, metric, often

from cv_core.errors import AppError, ProviderError, ProviderTimeout, ServiceUnavailableError
from cv_core.nba_calendar import nba_date_et
from cv_core.season import previous_season
from core.settings import settings
from core.tracing import timed
from schemas.ai import AiToolCall
from services.clients.anthropic_client import get_client
from cv_core.schedule_service import get_season_bounds

FALLBACK_BETA = "server-side-fallback-2026-07-01"

LOOK = ("AI_MISCONFIGURED is our key or our credit at Anthropic. AI_UNAVAILABLE, AI_BUSY and AI_TIMEOUT are most likely "
        "Anthropic's side: look at status.claude.com. Anything else is ours: the point's detail names the turn in "
        "usr.ai_turns, and the log has the rest.")
CALLS = metric(
    "ai.call", "A turn of Dime's, or one read of the analyst's, from the question to the answer", subject="feature",
    unit="ms", alert=[
        in_a_row(3, level="warning", title="Dime or the analyst isn't getting answers", do=LOOK),
        often(5, of=20, level="warning", title="Dime or the analyst often gets no answer", do=LOOK),
    ])
OK, DECLINED = "ok", "AI_DECLINED"


@dataclass
class _Run:
    """What one request spent, accumulated across its model calls."""

    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    fallback: bool = False
    declined_attempts_billed: int = 0
    model: str = ""
    stop_reason: str | None = None
    request_ids: list[str] = field(default_factory=list)
    tool_calls: list[AiToolCall] = field(default_factory=list)
    # Player, team and league names the lookups and the view supplied (for the number check)
    names: set[str] = field(default_factory=set)

    def record(self, response: Any) -> None:
        usage = response.usage
        self.model_calls += 1
        self._add(usage)
        # Top-level usage covers only the attempt that served the message. When a
        # fallback served it (a fallback_message iteration), the attempts that
        # declined are `message` iterations: one declined before any output is
        # not billed, one declined mid-output is -- so count those too, or the
        # meters come up short on exactly the requests that cost extra.
        entries = usage.iterations or []
        if any(getattr(entry, "type", None) == "fallback_message" for entry in entries):
            self.fallback = True
            for entry in entries:
                if getattr(entry, "type", None) == "message" and (getattr(entry, "output_tokens", 0) or 0) > 0:
                    self._add(entry)
                    self.declined_attempts_billed += 1
        self.model = response.model
        self.stop_reason = response.stop_reason
        request_id = getattr(response, "_request_id", None)
        if request_id:
            self.request_ids.append(request_id)

    def _add(self, usage: Any) -> None:
        self.input_tokens += getattr(usage, "input_tokens", 0) or 0
        self.output_tokens += getattr(usage, "output_tokens", 0) or 0
        self.cache_read_input_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cache_creation_input_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0


def record_call(feature: str, run: _Run, outcome: str, *, ms: int, cost_micros: int, **ids: Any) -> None:
    """How one turn or one read went: `ok`, `AI_DECLINED` (the model wouldn't, which is a normal no), or the code of
    what went wrong. Its money is here to be seen beside it: usr.ai_spend is what the budgets go by."""
    said: dict[str, Any] = {
        "value": ms, "feature": feature, "model": run.model or None,
        "detail": {**ids, "cost_micros": cost_micros, "model_calls": run.model_calls, "input_tokens": run.input_tokens,
                   "output_tokens": run.output_tokens, "cache_read_input_tokens": run.cache_read_input_tokens,
                   "cache_creation_input_tokens": run.cache_creation_input_tokens},
    }
    if outcome == OK:
        CALLS.ok(**said)
    elif outcome == DECLINED:
        CALLS.refused(outcome, **said)
    else:
        CALLS.failed(outcome, **said)


def _served_content(content: list[Any]) -> list[Any]:
    """The blocks to carry forward from a response.

    A `fallback` block marks where a declining model handed over. Blocks before
    the last marker belong to the model that declined: its text is continuation
    context and stays, anything else (thinking, tool calls) goes. The markers
    themselves are audit-only.
    """
    last = max((i for i, block in enumerate(content) if block.type == "fallback"), default=-1)
    return [
        block
        for i, block in enumerate(content)
        if block.type != "fallback" and (i > last or block.type == "text")
    ]


def map_sdk_error(exc: anthropic.AnthropicError) -> AppError:
    """The SDK's errors on the app's taxonomy.

    Most specific first: every status error subclasses APIStatusError, and
    APITimeoutError subclasses APIConnectionError.
    """
    if isinstance(exc, anthropic.APITimeoutError):
        return ProviderTimeout("anthropic", "The assistant timed out; try again", error_code="AI_TIMEOUT")
    if isinstance(exc, anthropic.APIConnectionError):
        return ProviderError("anthropic", "The assistant is unreachable; try again", error_code="AI_UNAVAILABLE")
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return ServiceUnavailableError("AI_MISCONFIGURED", "The assistant is unavailable")
    if isinstance(exc, anthropic.RateLimitError):
        return ProviderError("anthropic", "The assistant is busy; try again in a minute", error_code="AI_BUSY")
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return ProviderError("anthropic", "The assistant is unavailable; try again", error_code="AI_UNAVAILABLE")
    # 400/404/413, or a malformed stream: a request we built wrong is a bug on our side, not an outage
    return AppError("AI_REQUEST_REJECTED", "The assistant couldn't process that question", status_code=500)


async def _create(*, max_retries: int | None = None, **kwargs: Any) -> Any:
    """One Messages API call, with the SDK's errors mapped onto the app's taxonomy.
    `max_retries` replaces the client's own for this call: 0 is one attempt."""
    try:
        client = get_client()
        if max_retries is not None:
            client = client.with_options(max_retries=max_retries)
        with timed("claude", "POST claude messages"):
            return await client.beta.messages.create(**kwargs)
    except anthropic.AnthropicError as exc:
        raise map_sdk_error(exc) from exc


_NAME_KEYS = ("name", "team_name", "league_name")


def _names_in(content: str) -> set[str]:
    """Every name-like string value in a tool result's JSON, at any depth."""
    try:
        data = json.loads(content)
    except ValueError:
        return set()
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _NAME_KEYS and isinstance(value, str):
                    found.add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    walk(data)
    return found


def _season_line_sync() -> str:
    """Which season "this season" means today. Before opening night it's last
    season's games that exist -- StatMuse and our own views both answer with those."""
    current = settings.nba_season
    try:
        opening = get_season_bounds().opening_night
    except Exception:
        return f"NBA season: {current}."
    if nba_date_et() < opening:
        return (f"NBA season: {current} starts {opening.isoformat()}; "
                f"the latest season with games is {previous_season(current)}.")
    return f"NBA season: {current}, in progress."


async def _season_line() -> str:
    # The calendar is a cached file read, but the first one still touches disk
    return await asyncio.to_thread(_season_line_sync)
