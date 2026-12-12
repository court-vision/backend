"""
The 90-day redaction of AI question text, away from the insert it usually rides on
(services/ai/questions.py): cron-runner's question-retention job calls it once a day (POST
/v1/internal/jobs/ai/questions/redact), so the policy holds when nobody is asking anything. Until the
trigger runner's step 3 each API worker ran it at startup and then in a daily loop of its own.

No database: the sweep's SQL is covered in tests/integration/test_ai_questions_integration.py. What is
pinned here is that the sweep reports what it did, that a failing one is logged and raised (so the job
is reported failed), and that a startup no longer sweeps.
"""

import asyncio
from types import SimpleNamespace

import pytest

import main
from services.ai import questions


@pytest.fixture
def logged(monkeypatch):
    lines = []
    log = SimpleNamespace(info=lambda event, **kw: lines.append((event, kw)),
                          exception=lambda event, **kw: lines.append((event, kw)))
    monkeypatch.setattr(questions, "get_logger", lambda: log)
    return lines


@pytest.mark.unit
def test_the_sweep_answers_the_rows_it_redacted(logged, monkeypatch):
    async def sweep():
        return 3
    monkeypatch.setattr(questions, "_sweep", sweep)

    assert asyncio.run(questions.redact_expired("clock")) == 3
    assert logged == [("ai_questions_redacted", {"rows": 3, "trigger": "clock"})]


@pytest.mark.unit
def test_a_failing_sweep_is_logged_and_raised(logged, monkeypatch):
    async def sweep():
        raise RuntimeError("database gone")
    monkeypatch.setattr(questions, "_sweep", sweep)

    with pytest.raises(RuntimeError):
        asyncio.run(questions.redact_expired("clock"))
    assert logged == [("ai_question_retention_failed", {"trigger": "clock"})]


@pytest.mark.unit
def test_a_startup_no_longer_sweeps(monkeypatch):
    """Each of the four workers swept at startup and daily; the daily clock job does it once."""
    swept = []

    async def sweep():
        swept.append(True)
        return 0

    async def stopped():
        return None
    monkeypatch.setattr(questions, "_sweep", sweep)
    for name in ("setup_logging", "init_db", "start_db_runtime", "start_cpu_runtime", "start_provider_runtime",
                 "start_blocking_provider_runtime", "start_sqlmate_runtime", "start_fantasy_writer_runtime",
                 "assert_calendar_available", "close_db"):
        monkeypatch.setattr(main, name, lambda *args, **kwargs: None)
    for name in ("stop_sqlmate_runtime", "stop_fantasy_writer_runtime", "stop_provider_runtime",
                 "stop_blocking_provider_runtime", "stop_cpu_runtime", "stop_db_runtime"):
        monkeypatch.setattr(main, name, stopped)
    monkeypatch.setattr(main, "warm_request_path", lambda *args, **kwargs: stopped())
    monkeypatch.setattr(main, "start_loop_watchdog", lambda loop, stall: SimpleNamespace(stop=lambda: None))

    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0.01)
    asyncio.run(asyncio.wait_for(run(), timeout=5))

    assert swept == []
