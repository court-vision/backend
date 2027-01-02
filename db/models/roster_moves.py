"""
usr.roster_moves — every roster write Court Vision sent (or tried to send) to a
provider on a user's behalf: lineup slot moves (manual or automatic) and
add/drop transactions (manual, or a scheduled pickup's), and a scheduled pickup's
waiver claims, put in and taken back, told apart by `kind`. `applied` says of a claim
that ESPN took it. One that ESPN then ran without giving the player, or that was taken
back, becomes `rejected` with what it was in `error` (migration 0136).

The row is the audit trail and the auto-run dedup: a partial unique index keeps
one *counted* auto attempt (applied / applied_unverified / noop) per team per
day, while rejected / failed rows — and every manual or scheduled row — may
repeat. `source` 'scheduled' is the scheduled-pickup executor's (migration
0028); it stays outside the auto index and the auto dedup, as does 'autopilot' (migration
0044): a write Dime made on its own (services/dime/acting.py).
Backend-only; data-platform never reads or writes it.
"""

from datetime import datetime

from peewee import AutoField, CharField, DateField, DateTimeField, ForeignKeyField, IntegerField, TextField
from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User

SOURCES = ("manual", "auto", "scheduled", "availability", "autopilot")
KINDS = ("lineup", "transaction", "claim", "claim_cancel")
STATUSES = ("applied", "applied_unverified", "rejected", "failed", "noop")
COUNTED_AUTO_STATUSES = ("applied", "applied_unverified", "noop")
NOTHING_CHANGED = ("rejected", "noop")      # ESPN said no, or there was nothing to send


class RosterMove(BaseModel):
    id = AutoField()
    user = ForeignKeyField(User, on_delete="CASCADE", backref="roster_moves")
    team = ForeignKeyField(Team, on_delete="CASCADE", backref="roster_moves")
    nba_date = DateField()
    scoring_period_id = IntegerField(null=True)
    source = CharField(max_length=16)          # manual | auto | scheduled | availability | autopilot
    kind = CharField(max_length=12, default="lineup")   # lineup | transaction | claim | claim_cancel
    status = CharField(max_length=20)          # applied | applied_unverified | rejected | failed | noop
    # lineup rows: [{player_id, from_slot_id, to_slot_id, role, note}]
    # every other kind: [{player_id, action: "add" | "drop", name}], the claim's own two on the row that takes it back
    moves = BinaryJSONField(default=list)
    provider_status = IntegerField(null=True)  # ESPN's HTTP status, when a write was attempted
    error = TextField(null=True)
    idempotency_key = CharField(max_length=96, null=True)
    trigger_player_id = IntegerField(null=True)  # availability rows: the NBA id whose verdict changed
    created_at = DateTimeField(default=datetime.utcnow)
    settled_at = DateTimeField(null=True)       # the last that was heard of it (services/moves/move_door.py)

    class Meta:
        table_name = "roster_moves"
        schema = "usr"

    def __repr__(self):
        return f"<RosterMove(team={self.team_id}, date={self.nba_date}, source={self.source}, status={self.status})>"
