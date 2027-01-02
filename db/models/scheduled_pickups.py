"""
usr.scheduled_pickups — a free-agent add (optionally with a drop) a user asked
Court Vision to make for a later ESPN day. The flows service's Pickup object
says when each is tried, and the backend's step claims the row and settles it
(services/steps/pickup_flow.py). The writes themselves are audited in usr.roster_moves
under source 'scheduled' (the two audit ids and the lane id are plain columns
here; the FKs live in the schema, migrations 0028 and 0030). A stream lane's
pickups carry its `lane_id`.

The backend writes it. Data-platform only reads it, in SQL of its own: the
ledger's own writes (services/ledger_rebuild.py there) and the stuck-pickups
check (services/data_quality_service.py there).
"""

from datetime import datetime, timezone

from peewee import AutoField, BooleanField, CharField, DateField, DateTimeField, ForeignKeyField, IntegerField, TextField

from db.base import BaseModel
from cv_core.db.models.teams import Team
from cv_core.db.models.users import User

STATUSES = ("pending", "executed", "skipped", "failed", "cancelled", "expired")
SETTLED_STATUSES = ("executed", "skipped", "failed", "cancelled", "expired")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ScheduledPickup(BaseModel):
    id = AutoField()
    user = ForeignKeyField(User, on_delete="CASCADE", backref="scheduled_pickups")
    team = ForeignKeyField(Team, on_delete="CASCADE", backref="scheduled_pickups")
    add_player_id = IntegerField()                 # ESPN player id
    drop_player_id = IntegerField(null=True)       # ESPN player id; NULL = an open seat
    add_name = CharField(max_length=120)
    add_team = CharField(max_length=8, null=True)
    drop_name = CharField(max_length=120, null=True)
    drop_team = CharField(max_length=8, null=True)
    scoring_period_id = IntegerField()             # ESPN day D
    nba_date = DateField()
    not_before_at = DateTimeField()                # first attempt (UTC)
    deadline_at = DateTimeField(null=True)         # D's first tip-off; NULL = until the day passes
    next_attempt_at = DateTimeField(null=True)     # a deferred retry, or the claim lease
    attempts = IntegerField(default=0)
    last_attempt_at = DateTimeField(null=True)
    status = CharField(max_length=12, default="pending")
    reason = CharField(max_length=40, null=True)
    detail = TextField(null=True)
    audit_id = IntegerField(null=True)             # usr.roster_moves row of the add/drop
    lineup_audit_id = IntegerField(null=True)      # usr.roster_moves row of the seat-on-day-D move
    seated_slot_id = IntegerField(null=True)
    created_at = DateTimeField(default=_now)
    updated_at = DateTimeField(default=_now)
    executed_at = DateTimeField(null=True)
    lane_id = IntegerField(null=True)              # usr.stream_lanes row when a lane made it
    made_by_autopilot = BooleanField(default=False)  # Dime scheduled it on its own: its writes are source autopilot
    start_over_idle = BooleanField(default=False)  # on a full lineup he starts over a starter with no game (0128)
    claim_on_waivers = BooleanField(default=False)  # still on waivers the evening before: claim him, don't wait (0136)
    claim_id = CharField(max_length=64, null=True)  # ESPN's id for the claim it put in (0136)

    class Meta:
        table_name = "scheduled_pickups"
        schema = "usr"

    def __repr__(self):
        return (f"<ScheduledPickup(id={self.id}, team={self.team_id}, add={self.add_player_id}, "
                f"day={self.scoring_period_id}, status={self.status})>")
