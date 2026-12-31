"""
usr.late_scratches and usr.late_scratch_teams (migration 0083): which verdict changes the late-scratch
swap has answered, and for which teams, so a change is answered once however often it is brought
(services/steps/late_scratch_flow.py). Backend-only.
"""

from datetime import datetime, timezone

from peewee import CharField, CompositeKey, DateField, DateTimeField, ForeignKeyField, IntegerField

from db.base import BaseModel
from cv_core.db.models.teams import Team


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LateScratch(BaseModel):
    """One change of a player's verdict for a night (`changed_at` says which): being answered since
    `claimed_at`, or answered for every team that wants it."""

    player_id = IntegerField()                 # nba.players.id
    game_date = DateField()
    changed_at = DateTimeField()
    verdict = CharField(max_length=12)
    claimed_at = DateTimeField(null=True)
    answered_at = DateTimeField(null=True)
    tries = IntegerField(default=0)            # how many times it was claimed

    class Meta:
        table_name = "late_scratches"
        schema = "usr"
        primary_key = CompositeKey("player_id", "game_date", "changed_at")


class LateScratchTeam(BaseModel):
    """A team that has had its answer to a change: a later pass over the change skips it."""

    player_id = IntegerField()
    game_date = DateField()
    changed_at = DateTimeField()
    team = ForeignKeyField(Team, column_name="team_id", on_delete="CASCADE")
    answered_at = DateTimeField(default=_now)

    class Meta:
        table_name = "late_scratch_teams"
        schema = "usr"
        primary_key = CompositeKey("player_id", "game_date", "changed_at", "team")
