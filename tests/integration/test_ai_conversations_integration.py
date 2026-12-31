"""
Integration: the AI agent's conversations against the real schema (migration 0032).

The claim that keeps two turns off one conversation, the running turn it shows
until the turn is written (migration 0060), the history a new turn replays (finished turns only, in order, never edited), the spend ledger the
monthly caps read (reservations under a lock, settled with the turn, kept when
a conversation is deleted), and the scoping: another user's conversation reads
as missing.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR
from db.models.ai_conversations import AiConversation, AiSpend, AiTurn
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User
from services.dime import conversations, spend

pytestmark = [pytest.mark.integration]

HOLD = timedelta(seconds=180)


def _user(n):
    return User.create(email=f"agent{n}@courtvision.dev", clerk_user_id=f"user_agent_{n}",
                       created_at=datetime.now(timezone.utc))


def _team(user):
    info = {"provider": "espn", "league_id": 1234, "team_name": "Mine", "year": 2027}
    return Team.create(user_id=user.user_id, team_identifier="1234Mine", league_info=json.dumps(info))


def run(coro):
    return asyncio.run(coro)


def _turn(user, n, outcome="ok", cost=1000, **extra):
    messages = [{"role": "user", "content": f"q{n}"},
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": f"s{n}"},
                                                  {"type": "text", "text": f"a{n}"}]}]
    return {"user_id": user.user_id, "message": f"q{n}", "outcome": outcome,
            "messages": messages if outcome == "ok" else None,
            "results": {f"r{n}": {"tool": "get_matchup", "input": {}, "data": {"n": n}}} if outcome == "ok" else {},
            "parts": [{"kind": "text", "text": f"a{n}"}], "cost_micros": cost, "context_tokens": 1000 * n, **extra}


class TestConversations:
    def test_scoped_to_their_user(self, integration_db):
        me, other = _user(1), _user(2)
        conv = run(conversations.create(me.user_id, None))

        assert run(conversations.get(conv.id, me.user_id)).id == conv.id
        assert run(conversations.get(conv.id, other.user_id)) is None
        assert run(conversations.delete(conv.id, other.user_id)) is False
        assert run(conversations.claim(conv.id, other.user_id, HOLD)) is False

    def test_one_turn_at_a_time_and_a_lapsed_claim_frees_itself(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))

        assert run(conversations.claim(conv.id, me.user_id, HOLD)) is True
        assert run(conversations.claim(conv.id, me.user_id, HOLD)) is False
        run(conversations.release(conv.id))
        assert run(conversations.claim(conv.id, me.user_id, HOLD)) is True

        AiConversation.update(busy_until=datetime.now(timezone.utc) - timedelta(seconds=1)).execute()
        assert run(conversations.claim(conv.id, me.user_id, HOLD)) is True

    def test_writing_a_turn_releases_the_claim_and_names_the_conversation_once(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        run(conversations.claim(conv.id, me.user_id, HOLD))

        run(conversations.record(conv.id, _turn(me, 1), title="first question"))
        run(conversations.record(conv.id, _turn(me, 2), title="second question"))

        stored = AiConversation.get_by_id(conv.id)
        assert stored.busy_until is None
        assert stored.title == "first question"
        assert run(conversations.claim(conv.id, me.user_id, HOLD)) is True

    def test_a_running_turn_shows_until_its_row_is_written(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        started = datetime.now(timezone.utc)
        assert run(conversations.claim(conv.id, me.user_id, HOLD,
                                       pending=conversations.pending_turn("q1", started))) is True

        def shown():
            row = AiConversation.get_by_id(conv.id)
            return conversations.running(row, list(AiTurn.select().where(AiTurn.conversation_id == conv.id)))

        assert shown() == {"message": "q1", "started_at": started.isoformat(), "status": "Thinking", "parts": [],
                           "after": 0}
        so_far = conversations.pending_turn("q1", started, status=None, parts=[{"kind": "text", "text": "Dur\x00en"}])
        run(conversations.save_progress(conv.id, so_far))
        assert shown()["parts"] == [{"kind": "text", "text": "Duren"}] and shown()["status"] is None
        assert shown()["after"] == 0

        # Written: the turn and the pending one's end land together, and a save that arrives late changes nothing
        run(conversations.record(conv.id, _turn(me, 1)))
        run(conversations.save_progress(conv.id, so_far))
        row = AiConversation.get_by_id(conv.id)
        assert row.pending is None and row.busy_until is None and shown() is None

    def test_the_turn_before_is_never_taken_for_the_running_one(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        run(conversations.claim(conv.id, me.user_id, HOLD))
        run(conversations.record(conv.id, _turn(me, 1)))
        # The next request read its clock while the turn before was still being written
        started = datetime.now(timezone.utc) - timedelta(seconds=1)
        AiTurn.update(created_at=datetime.now(timezone.utc)).execute()
        assert run(conversations.claim(conv.id, me.user_id, HOLD,
                                       pending=conversations.pending_turn("q2", started))) is True

        def shown():
            row = AiConversation.get_by_id(conv.id)
            return conversations.running(row, list(AiTurn.select().where(AiTurn.conversation_id == conv.id)))

        assert shown()["message"] == "q2"
        run(conversations.save_progress(conv.id, conversations.pending_turn("q2", started, status="Reading")))
        assert shown()["status"] == "Reading"
        run(conversations.record(conv.id, _turn(me, 2)))
        assert shown() is None

    def test_a_late_save_from_the_turn_before_leaves_the_next_one_alone(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        first = datetime.now(timezone.utc) - timedelta(seconds=30)
        run(conversations.claim(conv.id, me.user_id, HOLD, pending=conversations.pending_turn("q1", first)))
        run(conversations.record(conv.id, _turn(me, 1)))
        second = datetime.now(timezone.utc)
        run(conversations.claim(conv.id, me.user_id, HOLD, pending=conversations.pending_turn("q2", second)))

        # The first turn's last save was still on its way to the database when the second took over
        run(conversations.save_progress(conv.id, conversations.pending_turn("q1", first, status=None)))
        row = AiConversation.get_by_id(conv.id)
        assert row.pending["message"] == "q2" and row.pending["status"] == "Thinking"

    def test_a_released_or_lapsed_claim_shows_no_running_turn(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        started = datetime.now(timezone.utc)
        run(conversations.claim(conv.id, me.user_id, HOLD, pending=conversations.pending_turn("q1", started)))
        run(conversations.release(conv.id))
        assert AiConversation.get_by_id(conv.id).pending is None

        # A process that died mid-turn: its pending stays until the next claim, but not past its claim
        run(conversations.claim(conv.id, me.user_id, HOLD, pending=conversations.pending_turn("q2", started)))
        AiConversation.update(busy_until=datetime.now(timezone.utc) - timedelta(seconds=1)).execute()
        assert conversations.running(AiConversation.get_by_id(conv.id), []) is None
        run(conversations.save_progress(conv.id, conversations.pending_turn("q2", started, status="Late")))
        assert AiConversation.get_by_id(conv.id).pending["status"] == "Thinking"
        # A check-in's claim shows none, and takes a dead turn's with it
        run(conversations.claim(conv.id, me.user_id, HOLD))
        assert AiConversation.get_by_id(conv.id).pending is None

    def test_history_is_the_finished_turns_in_order(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        for n, outcome in [(1, "ok"), (2, "AI_TIMEOUT"), (3, "ok")]:
            run(conversations.record(conv.id, _turn(me, n, outcome)))

        history = run(conversations.history(conv.id, me.user_id))

        assert [m["content"] for m in history.messages if m["role"] == "user"] == ["q1", "q3"]
        # Thinking blocks come back byte for byte, signature included
        assert history.messages[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "s1"}
        assert set(history.results) == {"r1", "r3"}
        assert (history.turns, history.context_tokens) == (2, 3000)
        # The failed turn is still listed, and still cost money
        assert [t.outcome for t in run(conversations.turns_of(conv.id, me.user_id))] == ["ok", "AI_TIMEOUT", "ok"]

    def test_a_conversation_fills_up(self, integration_db, monkeypatch):
        from core.settings import settings
        monkeypatch.setattr(settings, "ai_agent_max_turns", 2)
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        run(conversations.record(conv.id, _turn(me, 1)))
        assert run(conversations.history(conv.id, me.user_id)).full is False
        run(conversations.record(conv.id, _turn(me, 2)))
        assert run(conversations.history(conv.id, me.user_id)).full is True

    def test_nul_is_stripped_before_it_reaches_jsonb(self, integration_db):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))

        turn_id = run(conversations.record(conv.id, _turn(me, 1, parts=[{"kind": "text", "text": "a\x00b"}])))

        assert AiTurn.get_by_id(turn_id).parts == [{"kind": "text", "text": "ab"}]

    def test_listing_counts_turns_and_deleting_takes_them_along(self, integration_db):
        me = _user(1)
        a = run(conversations.create(me.user_id, None))
        b = run(conversations.create(me.user_id, None))
        run(conversations.record(a.id, _turn(me, 1)))
        run(conversations.record(a.id, _turn(me, 2)))

        listed = run(conversations.list_for(me.user_id))
        assert [(item["conversation"].id, item["turns"]) for item in listed] == [(a.id, 2), (b.id, 0)]

        assert run(conversations.delete(a.id, me.user_id)) is True
        assert AiTurn.select().count() == 0

    def test_a_deleted_team_leaves_the_conversation_unpinned(self, integration_db):
        me = _user(1)
        team = _team(me)
        conv = run(conversations.create(me.user_id, team.team_id))

        team.delete_instance()

        assert AiConversation.get_by_id(conv.id).team_id_id is None

    def test_feedback_is_the_caller_s_own(self, integration_db):
        me, other = _user(1), _user(2)
        conv = run(conversations.create(me.user_id, None))
        turn_id = run(conversations.record(conv.id, _turn(me, 1)))

        assert run(conversations.set_feedback(turn_id, other.user_id, "down")) is False
        assert run(conversations.set_feedback(turn_id, me.user_id, "up")) is True
        assert AiTurn.get_by_id(turn_id).feedback == "up"


class TestSpendLedger:
    @pytest.fixture
    def caps(self, monkeypatch):
        from core.settings import settings
        monkeypatch.setattr(settings, "ai_agent_user_ids", [1, 2])
        monkeypatch.setattr(settings, "ai_monthly_budget_usd", 10.0)
        monkeypatch.setattr(settings, "ai_agent_turn_max_usd", 1.0)

    def test_sums_this_month_per_user_and_for_everyone(self, integration_db, caps):
        me, other = _user(1), _user(2)
        mine = run(conversations.create(me.user_id, None))
        theirs = run(conversations.create(other.user_id, None))
        for user, conv, cost in [(me, mine, 40_000), (me, mine, 10_000), (other, theirs, 5_000)]:
            reservation = run(spend.reserve(user.user_id))
            run(conversations.record(conv.id, _turn(user, 1, cost=cost), reservation_id=reservation))
        AiSpend.create(user_id=me.user_id, cost_micros=999_000, settled=True,
                       created_at=spend.month_start() - timedelta(days=1))

        s = run(spend.month_spend(me.user_id))

        assert (s.user, s.total) == (50_000, 55_000)
        assert (s.user_cap, s.total_cap) == (5_000_000, 10_000_000)

    def test_recording_a_turn_settles_its_reservation(self, integration_db, caps):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        reservation = run(spend.reserve(me.user_id))
        assert AiSpend.get_by_id(reservation).cost_micros == 1_000_000

        turn_id = run(conversations.record(conv.id, _turn(me, 1, cost=23_000), reservation_id=reservation))

        row = AiSpend.get_by_id(reservation)
        assert (row.cost_micros, row.settled, row.turn_id_id) == (23_000, True, turn_id)

    def test_deleting_a_conversation_keeps_its_spend(self, integration_db, caps):
        me = _user(1)
        conv = run(conversations.create(me.user_id, None))
        reservation = run(spend.reserve(me.user_id))
        run(conversations.record(conv.id, _turn(me, 1, cost=700_000), reservation_id=reservation))

        run(conversations.delete(conv.id, me.user_id))

        assert AiTurn.select().count() == 0
        assert run(spend.month_spend(me.user_id)).user == 700_000

    def test_an_unsettled_reservation_counts_at_the_ceiling_and_a_cancelled_one_not_at_all(self, integration_db, caps):
        me = _user(1)
        kept = run(spend.reserve(me.user_id))
        dropped = run(spend.reserve(me.user_id))
        run(spend.cancel(dropped))

        assert run(spend.month_spend(me.user_id)).user == 1_000_000
        assert AiSpend.get_by_id(kept).settled is False

    def test_a_reservation_past_a_cap_is_refused(self, integration_db, caps):
        from cv_core.errors import AppError
        me = _user(1)
        for _ in range(5):  # $5 user cap, $1 each
            run(spend.reserve(me.user_id))

        with pytest.raises(AppError) as err:
            run(spend.reserve(me.user_id))
        assert err.value.error_code == "AI_USER_BUDGET_REACHED"

    def test_a_reservation_waits_for_the_ledger_lock(self, integration_db, caps):
        """The check and the insert run under one lock, so a turn starting while
        another reserves waits for it instead of reading the same total. Held
        here from a second connection: the reservation must not finish until
        it is let go."""
        import os

        import psycopg2

        me = _user(1)
        holder = psycopg2.connect(os.environ["DATABASE_URL"])
        try:
            with holder.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (spend._LEDGER_LOCK,))

            async def contend():
                task = asyncio.ensure_future(spend.reserve(me.user_id))
                await asyncio.sleep(0.5)
                waited = not task.done()
                holder.rollback()  # ends the transaction, and with it the lock
                return waited, await asyncio.wait_for(task, 5)

            waited, reservation = run(contend())
        finally:
            holder.close()

        assert waited
        assert AiSpend.get_by_id(reservation).cost_micros == 1_000_000


def _has_pending_column():
    return db.execute_sql(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'usr' AND table_name = 'ai_conversations' "
        "AND column_name = 'pending'").fetchone() is not None


def test_0060_rollback_applies_and_the_forward_file_restores_it(integration_db):
    forward = (Path(MIGRATIONS_DIR) / "0060__ai_turn_progress.sql").read_text()
    rollback = (Path(MIGRATIONS_DIR) / "0060__ai_turn_progress.rollback.sql").read_text()
    try:
        db.execute_sql(rollback)
        assert not _has_pending_column()
    finally:
        db.execute_sql(forward)
    assert _has_pending_column()
    me = _user(1)
    conv = run(conversations.create(me.user_id, None))
    assert run(conversations.claim(conv.id, me.user_id, HOLD,
                                   pending=conversations.pending_turn("q", datetime.now(timezone.utc)))) is True
