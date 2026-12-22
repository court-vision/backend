"""
nba.model_scores (migration 0078): how the pricing model's stored lines did, a
night at a time.

One row per night and `days_ahead`: 0 judges the night on the live projection
of its own morning (nba.player_projections, source `cv_live`), 7 and 28 on the
ones stored a week and four weeks before it. `score` is what the pricing
engine answered (features, `engine/src/scorecard.rs`): sums, never averages, so
any stretch of nights is read by adding rows up. `nights` is what was said and
what happened player by player, on the `days_ahead` 0 row alone.

data-platform's model_score pipeline writes it (`replace_night`) and its dashboard's
Model page reads it. No price depends on it, and every row can be made again
from the stored projections and the box scores.

Mirrored byte-for-byte between backend and data-platform
(scripts/check_backend_mirror.py).
"""

from datetime import date, datetime, timezone
from typing import Optional
from uuid import UUID

from peewee import (
    CharField,
    CompositeKey,
    DateField,
    DateTimeField,
    IntegerField,
    SmallIntegerField,
    TextField,
    UUIDField,
)
from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ModelScore(BaseModel):
    game_date = DateField()
    days_ahead = SmallIntegerField()
    season = CharField(max_length=7)
    version = TextField()                       # what the lines were built with (raw.version)
    players = IntegerField()                    # projected players whose team played
    played = IntegerField()                     # of those, how many did
    score = BinaryJSONField(index=False)
    nights = BinaryJSONField(null=True, index=False)
    updated_at = DateTimeField(default=_now)
    pipeline_run_id = UUIDField(null=True)

    class Meta:
        table_name = "model_scores"
        schema = "nba"
        primary_key = CompositeKey("game_date", "days_ahead")

    @classmethod
    def replace_night(
        cls, game_date: date, days_ahead: int, *, season: str, version: str, players: int, played: int, score: dict,
        nights: Optional[list[dict]], pipeline_run_id: Optional[UUID] = None,
    ) -> None:
        """Store a night's score in place of the one it had."""
        values = {
            cls.season: season, cls.version: version, cls.players: players, cls.played: played, cls.score: score,
            cls.nights: nights, cls.updated_at: _now(), cls.pipeline_run_id: pipeline_run_id,
        }
        (
            cls.insert({cls.game_date: game_date, cls.days_ahead: days_ahead, **values})
            .on_conflict(conflict_target=[cls.game_date, cls.days_ahead], preserve=list(values))
            .execute()
        )
