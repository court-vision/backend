"""
What every model call here shares (services/dime/service.py, guards.py), against a
scripted fake client: no network, no API key.

What is pinned here is the cost and safety envelope, not answer quality: the kill
switch, the settings that must not boot, the SDK's errors landing on the app's
error taxonomy, fallback boundaries honoured when echoing, a request's meters
counting what a declined attempt was billed, and what "this season" means today.
"""

import asyncio
from datetime import date
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from pydantic import ValidationError

from cv_core.errors import AppError, ProviderError, ProviderTimeout, ServiceUnavailableError
from core.settings import Settings, settings
from services.dime import guards, service


# ---- scripted responses ----

def text(t):
    return SimpleNamespace(type="text", text=t)


def tool_use(id_, name, input_):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=input_)


def fallback_marker():
    return SimpleNamespace(type="fallback")


def msg(stop_reason, *content, model="claude-opus-5", iterations=None,
        input_tokens=100, output_tokens=20, cache_read=0, cache_write=0):
    return SimpleNamespace(
        stop_reason=stop_reason, content=list(content), model=model, _request_id=f"req_{stop_reason}",
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                              cache_read_input_tokens=cache_read, cache_creation_input_tokens=cache_write,
                              iterations=iterations),
    )


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


@pytest.fixture
def script(monkeypatch):
    """Install a scripted client; returns the FakeMessages to inspect."""
    def install(*steps):
        fake = FakeMessages(steps)
        monkeypatch.setattr(service, "get_client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=fake)))
        return fake
    return install


def create(**kwargs):
    return asyncio.run(service._create(model="claude-opus-5", messages=[], **kwargs))


def spent(response):
    run = service._Run()
    run.record(response)
    return run


# ---- guards ----

@pytest.mark.unit
class TestGuards:
    def test_off_means_turned_away(self, monkeypatch):
        monkeypatch.setattr(settings, "ai_enabled", False)

        with pytest.raises(ServiceUnavailableError) as exc:
            guards.ensure_enabled()
        assert exc.value.error_code == "AI_DISABLED"

    def test_on_lets_the_request_through(self, monkeypatch):
        monkeypatch.setattr(settings, "ai_enabled", True)
        guards.ensure_enabled()

    def test_enabled_without_a_key_does_not_boot(self):
        with pytest.raises(ValidationError, match="ANTHROPIC_API_KEY"):
            Settings(ai_enabled=True, anthropic_api_key=None)

    def test_unknown_effort_does_not_boot(self):
        with pytest.raises(ValidationError, match="ai_agent_effort"):
            Settings(ai_agent_effort="turbo")


# ---- one Messages API call ----

@pytest.mark.unit
class TestCreate:
    def test_the_call_goes_to_the_client_as_given(self, script):
        fake = script(msg("end_turn", text("ok")))

        response = create(max_tokens=64)

        assert response.content[0].text == "ok"
        assert fake.calls == [{"model": "claude-opus-5", "messages": [], "max_tokens": 64}]

    @pytest.mark.parametrize("status, expected_type, code", [
        (429, ProviderError, "AI_BUSY"),
        (529, ProviderError, "AI_UNAVAILABLE"),
        (401, ServiceUnavailableError, "AI_MISCONFIGURED"),
        (400, AppError, "AI_REQUEST_REJECTED"),
    ])
    def test_sdk_errors_map_to_the_taxonomy(self, script, status, expected_type, code):
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx2.Response(status, request=request, json={"error": {"message": "x"}})
        error_cls = {429: anthropic.RateLimitError, 401: anthropic.AuthenticationError,
                     400: anthropic.BadRequestError}.get(status, anthropic.InternalServerError)
        script(error_cls("x", response=response, body=None))

        with pytest.raises(expected_type) as exc:
            create()
        assert exc.value.error_code == code

    def test_connection_errors_and_timeouts(self, script):
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        script(anthropic.APITimeoutError(request=request))
        with pytest.raises(ProviderTimeout) as exc:
            create()
        assert exc.value.error_code == "AI_TIMEOUT"

        script(anthropic.APIConnectionError(request=request))
        with pytest.raises(ProviderError) as exc:
            create()
        assert exc.value.error_code == "AI_UNAVAILABLE"


# ---- fallbacks ----

@pytest.mark.unit
class TestFallbackBoundaries:
    def test_blocks_before_the_boundary_keep_only_text(self):
        declined_call = tool_use("t0", "search_players", {"name": "x"})
        thinking = SimpleNamespace(type="thinking", thinking="")
        content = [text("partial "), declined_call, thinking, fallback_marker(), text("rest"),
                   tool_use("t1", "search_players", {"name": "y"})]

        kept = service._served_content(content)

        assert [b.type for b in kept] == ["text", "text", "tool_use"]
        assert kept[-1].id == "t1"

    def test_no_boundary_keeps_everything(self):
        content = [SimpleNamespace(type="thinking", thinking=""), text("a"), tool_use("t1", "x", {})]
        assert service._served_content(content) == content

    def test_a_fallback_is_reported(self):
        run = spent(msg("end_turn", fallback_marker(), text("Answered by the fallback."), model="claude-opus-4-8",
                        iterations=[SimpleNamespace(type="message"), SimpleNamespace(type="fallback_message")]))

        assert run.fallback is True
        assert run.model == "claude-opus-4-8"

    @staticmethod
    def _attempt(kind, input_tokens, output_tokens):
        return SimpleNamespace(type=kind, input_tokens=input_tokens, output_tokens=output_tokens,
                               cache_read_input_tokens=0, cache_creation_input_tokens=0)

    def test_an_attempt_declined_mid_output_is_counted(self):
        """Top-level usage covers only the serving attempt; the declined one was billed too."""
        run = spent(msg("end_turn", fallback_marker(), text("ok"), input_tokens=100, output_tokens=20,
                        iterations=[self._attempt("message", 80, 30), self._attempt("fallback_message", 100, 20)]))

        assert (run.input_tokens, run.output_tokens) == (180, 50)
        assert run.declined_attempts_billed == 1

    def test_an_attempt_declined_before_output_is_not_billed(self):
        run = spent(msg("end_turn", fallback_marker(), text("ok"), input_tokens=100, output_tokens=20,
                        iterations=[self._attempt("message", 80, 0), self._attempt("fallback_message", 100, 20)]))

        assert (run.input_tokens, run.output_tokens) == (100, 20)
        assert run.declined_attempts_billed == 0

    def test_without_a_fallback_the_serving_attempt_is_not_counted_twice(self):
        run = spent(msg("end_turn", text("ok"), input_tokens=100, output_tokens=20,
                        iterations=[self._attempt("message", 100, 20)]))

        assert (run.input_tokens, run.output_tokens) == (100, 20)
        assert run.fallback is False

    def test_the_meters_sum_across_calls(self):
        run = service._Run()
        run.record(msg("tool_use", tool_use("t1", "search_players", {"name": "a"}), cache_read=40))
        run.record(msg("end_turn", text("ok"), cache_write=10))

        assert (run.model_calls, run.input_tokens, run.output_tokens) == (2, 200, 40)
        assert (run.cache_read_input_tokens, run.cache_creation_input_tokens) == (40, 10)
        assert run.request_ids == ["req_tool_use", "req_end_turn"]


# ---- the season line ----

@pytest.mark.unit
class TestSeasonLine:
    """What "this season" means today. StatMuse took "this season" in the preseason
    to be 2024-25; naming the season in the user turn lets the model write "2025-26"."""

    @pytest.fixture
    def bounds(self, monkeypatch):
        monkeypatch.setattr(settings, "nba_season", "2026-27")
        monkeypatch.setattr(service, "get_season_bounds", lambda: SimpleNamespace(opening_night=date(2026, 10, 20)))
        return date

    def test_before_opening_night_it_points_at_last_season(self, bounds, monkeypatch):
        monkeypatch.setattr(service, "nba_date_et", lambda: bounds(2026, 9, 30))
        assert service._season_line_sync() == (
            "NBA season: 2026-27 starts 2026-10-20; the latest season with games is 2025-26.")

    def test_after_opening_night_it_is_this_season(self, bounds, monkeypatch):
        monkeypatch.setattr(service, "nba_date_et", lambda: bounds(2026, 11, 2))
        assert service._season_line_sync() == "NBA season: 2026-27, in progress."

    def test_without_a_calendar_it_still_names_the_season(self, monkeypatch):
        def boom():
            raise ValueError("no calendar")
        monkeypatch.setattr(service, "get_season_bounds", boom)
        assert service._season_line_sync().startswith("NBA season: ")
