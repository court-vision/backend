"""
nba.morning_inputs (migration 0084): everything the pricing engine read for a
morning, as it read it.

Most of what a morning is built from is overwritten as the season goes on (the
verdicts, who is on which team, the schedule, the notes), and the NBA corrects
its box scores for days. With this a morning can be built again exactly: with
the same weights it gives the rows that were stored, and with others it says
what they would have been.

data-platform writes it in the transaction that stores the morning's rows
(nba.player_projections, source `cv_live`), and replaces it with them.
`inputs` is the engine's own document (features `engine/src/replay/saved.rs`):
nothing outside the engine reads inside it.

Mirrored byte-for-byte between backend and data-platform
(scripts/check_backend_mirror.py).
"""

from datetime import datetime, timezone

from peewee import CharField, CompositeKey, DateField, UUIDField
from playhouse.postgres_ext import BinaryJSONField, DateTimeTZField

from db.base import BaseModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MorningInputs(BaseModel):
    season = CharField(max_length=7)
    as_of_date = DateField()
    notes = CharField(max_length=8)             # whose notes the stored rows read: hand | analyst
    inputs = BinaryJSONField(index=False)
    pipeline_run_id = UUIDField(null=True)      # the run that stored the rows built from it
    created_at = DateTimeTZField(default=_now)

    class Meta:
        table_name = "morning_inputs"
        schema = "nba"
        primary_key = CompositeKey("season", "as_of_date")
