"""
Integration: the old router's question log against the real schema (migration 0026).

Nothing writes to usr.ai_questions any more (the router's routes are gone); what
is left is the table's own rules, the daily 90-day text retention sweep for the
rows it still holds, and the cascade from a deleted user.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from peewee import IntegrityError

from db.base import db
from db.models.ai_questions import AiQuestion
from cv_core.db.models.users import User
from services.ai import questions

pytestmark = [pytest.mark.integration]


def _user(n):
    return User.create(email=f"ai{n}@courtvision.dev", clerk_user_id=f"user_ai_{n}", created_at=datetime.now(timezone.utc))


def _row(user, **overrides):
    return {"user_id": user.user_id, "question": "sengun last 15", "context": {"mode": "player"},
            "kind": "show", "target": {"type": "terminal", "mode": "player", "player_id": 1630578},
            "tool_calls": [{"name": "search_players", "input": {"name": "Sengun"}, "is_error": False}],
            "outcome": "ok", "model_calls": 2, "input_tokens": 900, **overrides}


class TestQuestionLog:
    def test_the_schema_refuses_unknown_kinds_and_feedback(self, integration_db):
        user = _user(2)
        for bad in ({"kind": "tell"}, {"feedback": "meh"}):
            with pytest.raises(IntegrityError), db.atomic():
                AiQuestion.insert(**_row(user, **bad)).execute()

    def test_the_daily_sweep_redacts_without_a_new_question(self, integration_db):
        """The sweep is its own job: the policy holds for the stored rows with no new question."""
        user = _user(9)
        now = datetime.now(timezone.utc)
        old = AiQuestion.insert(**_row(user, created_at=now - timedelta(days=91))).execute()
        recent = AiQuestion.insert(**_row(user, created_at=now - timedelta(days=89))).execute()

        assert asyncio.run(questions.redact_expired("clock")) == 1

        old_row, recent_row = AiQuestion.get_by_id(old), AiQuestion.get_by_id(recent)
        assert (old_row.question, old_row.context, old_row.kind) == (None, None, "show")
        assert (recent_row.question, recent_row.context) == ("sengun last 15", {"mode": "player"})
        assert AiQuestion.select().count() == 2
        # A second sweep finds nothing left to redact
        assert asyncio.run(questions.redact_expired("clock")) == 0

    def test_deleting_a_user_deletes_their_questions(self, integration_db):
        user = _user(6)
        question_id = AiQuestion.insert(**_row(user)).execute()

        User.delete().where(User.user_id == user.user_id).execute()

        assert AiQuestion.get_or_none(AiQuestion.id == question_id) is None
