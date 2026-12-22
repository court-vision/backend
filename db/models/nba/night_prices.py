"""
nba.night_prices (migration 0079): what the pricing engine said of a player's
game that night, each time it changed its mind.

The first row of a night is the price he had once the morning's projection was
stored; every later one is a price that had moved enough to matter, kept until
his game tips off (data-platform's `services/night_prices.py` decides both).
The engine holds only its newest states, in memory, so a price that is not
kept here is gone.

data-platform writes it, when gofer says the engine has priced again, and its
dashboard's Model page reads it.

Mirrored byte-for-byte between backend and data-platform
(scripts/check_backend_mirror.py).
"""

from datetime import date, datetime, timezone

from peewee import (
    BigIntegerField,
    CharField,
    CompositeKey,
    DateField,
    DoubleField,
    IntegerField,
)
from playhouse.postgres_ext import BinaryJSONField, DateTimeTZField

from db.base import BaseModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class NightPrice(BaseModel):
    game_date = DateField()
    player_id = IntegerField()
    priced_at = DateTimeTZField(default=_now)
    team = CharField(max_length=8)
    chance = DoubleField()                      # that he plays
    minutes = DoubleField()                     # if he plays
    points = DoubleField()                      # if he plays, at the standard scoring
    line = BinaryJSONField(index=False)         # if he plays, by stat
    state = BigIntegerField()                   # the engine's state it came from

    class Meta:
        table_name = "night_prices"
        schema = "nba"
        primary_key = CompositeKey("game_date", "player_id", "priced_at")

    @classmethod
    def of(cls, game_date: date) -> dict[int, list["NightPrice"]]:
        """Each player's prices for a night, oldest first."""
        prices: dict[int, list[NightPrice]] = {}
        for row in cls.select().where(cls.game_date == game_date).order_by(cls.player_id, cls.priced_at):
            prices.setdefault(row.player_id, []).append(row)
        return prices
