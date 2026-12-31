"""
The old router's question log, usr.ai_questions (migration 0026). The routes
that wrote it are gone; what is left is its retention.

Retention: text and context older than 90 days are nulled once a day, as a step
of the calendar's flow (services/steps/retention_flow.py). A sweep that fails is logged
and tried again. Once the last stored question is 90 days old the sweep has
nothing left to do, and the step, this module and the table can go.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from cv_core.logging import get_logger
from db.base import db_operation
from db.models.ai_questions import AiQuestion

RETENTION = timedelta(days=90)


def _redact_expired() -> int:
    cutoff = datetime.now(timezone.utc) - RETENTION
    return (AiQuestion
            .update(question=None, context=None)
            .where(AiQuestion.created_at < cutoff, AiQuestion.question.is_null(False))
            .execute())


@db_operation("ai.redact_expired_questions")
def _sweep() -> int:
    return _redact_expired()


async def redact_expired() -> int:
    """The retention sweep on its own, away from any insert: the rows redacted. A failure is
    logged and raised, so the step fails and the flow tries it again."""
    try:
        rows = await _sweep()
    except Exception:
        get_logger().exception("ai_question_retention_failed")
        raise
    get_logger().info("ai_questions_redacted", rows=rows)
    return rows
