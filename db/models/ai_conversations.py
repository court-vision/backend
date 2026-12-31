"""
usr.ai_conversations and usr.ai_turns — the AI agent's chats — usr.ai_spend,
the ledger its monthly caps sum (migration 0032, the CV AI plan § 1, § 6), and
usr.ai_proposals, the roster moves the agent proposed as chips (migration 0039), and
usr.ai_memory, the notes the agent keeps between conversations (migration 0041).
Migration 0042 adds a conversation's `kind` (a chat, or the conversation a check-in
started), the `shadow` proposal state and the spend `line` (services/dime/checkins.py).
Migration 0043 adds the steering chips (`kind` steer, lane, cancel_pickup) and their `action`
(services/dime/steering.py). Migration 0054 adds usr.ai_caps, the monthly caps set from the
dashboard that replace the environment's (services/dime/spend.py). Migration 0060 adds a
conversation's `pending`, the user's turn running now as shown so far (services/dime/conversations.py).

A turn's `messages` are replayed verbatim by every later turn of its
conversation, so they are written once and never edited; a failed turn has
none and is never replayed. Backend-only; data-platform never reads or writes
these tables.
"""

from datetime import datetime, timezone

from peewee import (
    BigAutoField, BigIntegerField, BooleanField, DateField, DateTimeField, DecimalField, ForeignKeyField, IntegerField,
    TextField,
)
from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AiConversation(BaseModel):
    id = BigAutoField(primary_key=True)
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    team_id = ForeignKeyField(Team, column_name="team_id", null=True, on_delete="SET NULL")
    title = TextField(null=True)
    # chat, or checkin: the conversation a check-in started (migration 0042)
    kind = TextField(default="chat")
    created_at = DateTimeField(default=_now)
    updated_at = DateTimeField(default=_now)
    busy_until = DateTimeField(null=True)
    # The user's turn running now, as shown so far; null when none runs (migration 0060)
    pending = BinaryJSONField(null=True)

    class Meta:
        table_name = "ai_conversations"
        schema = "usr"


class AiTurn(BaseModel):
    id = BigAutoField(primary_key=True)
    conversation_id = ForeignKeyField(AiConversation, column_name="conversation_id", on_delete="CASCADE")
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    created_at = DateTimeField(default=_now)
    message = TextField()
    messages = BinaryJSONField(null=True)
    results = BinaryJSONField(default=dict)
    parts = BinaryJSONField(default=list)
    tool_calls = BinaryJSONField(default=list)
    outcome = TextField()
    model = TextField(null=True)
    model_calls = IntegerField(default=0)
    input_tokens = IntegerField(default=0)
    output_tokens = IntegerField(default=0)
    cache_read_input_tokens = IntegerField(default=0)
    cache_creation_input_tokens = IntegerField(default=0)
    context_tokens = IntegerField(default=0)
    cost_micros = BigIntegerField(default=0)
    duration_ms = IntegerField(null=True)
    ungrounded_numbers = IntegerField(null=True)
    feedback = TextField(null=True)
    # The user's own note on the answer (migration 0034)
    comment = TextField(null=True)
    comment_at = DateTimeField(null=True)

    class Meta:
        table_name = "ai_turns"
        schema = "usr"


class AiSpend(BaseModel):
    """One turn's reservation, settled to its cost. Cascades from the user only:
    deleting a conversation leaves its spend counted."""

    id = BigAutoField(primary_key=True)
    # Null only on the analyst's line, whose reads belong to no user (migration 0053)
    user_id = ForeignKeyField(User, column_name="user_id", null=True, on_delete="CASCADE")
    turn_id = ForeignKeyField(AiTurn, column_name="turn_id", null=True, on_delete="SET NULL")
    created_at = DateTimeField(default=_now)
    cost_micros = BigIntegerField()
    settled = BooleanField(default=False)
    # desk (the AI desk's turns), autopilot (the check-ins') or analyst (the
    # morning reads of the live rankings): each has its own monthly budget
    # (migrations 0042, 0053)
    line = TextField(default="desk")

    class Meta:
        table_name = "ai_spend"
        schema = "usr"


class AiCap(BaseModel):
    """A monthly cap set from the dashboard (migration 0054): a line's when `user_id` is
    NULL, one user's on that line otherwise; line `app` is the whole app's cap, over every
    line (migration 0056). With no row the environment's number applies."""

    id = BigAutoField(primary_key=True)
    line = TextField()
    user_id = ForeignKeyField(User, column_name="user_id", null=True, on_delete="CASCADE")
    monthly_usd = DecimalField(max_digits=10, decimal_places=2)
    updated_at = DateTimeField(default=_now)
    updated_by = TextField(null=True)

    class Meta:
        table_name = "ai_caps"
        schema = "usr"


class AiProposal(BaseModel):
    """One move the agent proposed, shown as a chip: an add / drop (`propose_move`; `kind`
    transaction or scheduled, the player columns) or a day's slot moves (`propose_lineup`; `kind`
    lineup, `moves`). Player ids are ESPN's, as the writes take them, with the NBA id beside each.
    `state` is proposed, sent or dismissed, or shadow (made in a check-in: logged, never
    staged or sent; migration 0042); expired is read off `expires_at`. The send route fills
    `sent_at` and the write's `audit_id` (a transaction or lineup write) or `pickup_id` (a
    scheduled pickup); on an add or drop Dime sends itself those are there before the write goes
    out, while the chip is still proposed. A steering chip (`kind` steer, lane or cancel_pickup; migration 0043) holds
    what applying it does in `action`, and is marked sent by the Week desk route that applied it. A scheduled chip's
    `action` is how he joins a full lineup (`proposals.starts_over_idle`)."""

    id = BigAutoField(primary_key=True)
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    conversation_id = ForeignKeyField(AiConversation, column_name="conversation_id", on_delete="CASCADE")
    turn_id = ForeignKeyField(AiTurn, column_name="turn_id", null=True, on_delete="SET NULL")
    team_id = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    kind = TextField()                      # transaction | scheduled | lineup | steer | lane | cancel_pickup
    day = IntegerField()                    # matchup day index, 0 = the matchup's first day
    scoring_period_id = IntegerField()
    nba_date = DateField()
    add_player_id = IntegerField(null=True)   # ESPN
    add_nba_id = IntegerField(null=True)
    add_name = TextField(null=True)
    add_team = TextField(null=True)
    drop_player_id = IntegerField(null=True)  # ESPN
    drop_nba_id = IntegerField(null=True)
    drop_name = TextField(null=True)
    drop_team = TextField(null=True)
    reason = TextField()
    summary = TextField()
    projection = BinaryJSONField(null=True)
    moves = BinaryJSONField(null=True)      # lineup chips: the slot moves, as the lineup write takes them
    # Steering chips: what applying it does (services/dime/steering.py). A scheduled pickup's: whether he starts
    # over a starter with no game, when there is that to choose (proposals.starts_over_idle)
    action = BinaryJSONField(null=True)
    state = TextField(default="proposed")
    expires_at = DateTimeField()
    created_at = DateTimeField(default=_now)
    updated_at = DateTimeField(default=_now)
    sent_at = DateTimeField(null=True)
    audit_id = IntegerField(null=True)
    pickup_id = IntegerField(null=True)

    class Meta:
        table_name = "ai_proposals"
        schema = "usr"


class AiMemory(BaseModel):
    """One note in the agent's notebook. Never edited in place: a revision retires the
    row and writes its replacement (`replaces_id`), and forgetting retires it. `team_id`
    NULL is a note about the user, for every team; `author` is dime or user, and the
    user's own notes outrank the agent's (migration 0041)."""

    id = BigAutoField(primary_key=True)
    user_id = ForeignKeyField(User, column_name="user_id", on_delete="CASCADE")
    team_id = ForeignKeyField(Team, column_name="team_id", null=True, on_delete="CASCADE")
    kind = TextField()                       # plan | player | league | opponent | preference | lesson | note
    text = TextField()
    recheck_on = DateField(null=True)
    author = TextField()                     # dime | user
    conversation_id = ForeignKeyField(AiConversation, column_name="conversation_id", null=True,
                                      on_delete="SET NULL")
    replaces_id = BigIntegerField(null=True)
    created_at = DateTimeField(default=_now)
    retired_at = DateTimeField(null=True)
    retired_by = TextField(null=True)        # dime | user
    retired_reason = TextField(null=True)

    class Meta:
        table_name = "ai_memory"
        schema = "usr"
