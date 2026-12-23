"""
nba.game_plays and nba.game_play_feeds (migration 0080): every play of a game,
and how far each game has been read.

data-platform writes them (its `services/game_plays.py`): from the NBA's
play-by-play file while a game is on, and once more after the night. The
backend serves them (`GET /v1/games/{date}/{game_id}/plays`).

A game's plays only ever change in the transaction that moves its `rev`, which
is why a reader takes the feed row first and the plays second: a change landing
in between leaves it with a play it will be handed again, never one it misses.

Mirrored byte-for-byte between backend and data-platform
(scripts/check_backend_mirror.py).
"""

from datetime import datetime, timezone

from peewee import (
    BigIntegerField,
    BooleanField,
    CharField,
    CompositeKey,
    DateField,
    IntegerField,
    SmallIntegerField,
    TextField,
)
from playhouse.postgres_ext import ArrayField, DateTimeTZField

from db.base import BaseModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class GamePlayFeed(BaseModel):
    game_id = CharField(max_length=20, primary_key=True)
    game_date = DateField(index=True)
    rev = IntegerField()                        # one more each time the plays change
    final = BooleanField()                      # the file says the game ended
    etag = TextField(null=True)
    last_modified = DateTimeTZField(null=True)  # the file's, as last stored
    updated_at = DateTimeTZField(default=_now)

    class Meta:
        table_name = "game_play_feeds"
        schema = "nba"


class GamePlay(BaseModel):
    game_id = CharField(max_length=20)
    play_id = IntegerField()                    # the NBA's action number
    position = BigIntegerField()                # its place in the game
    period = SmallIntegerField()
    clock = CharField(max_length=20)            # left in the period, 'PT07M20.00S'
    happened_at = DateTimeTZField(null=True)
    kind = TextField()                          # the NBA's word: 2pt, 3pt, rebound, ...
    team = CharField(max_length=8, null=True)
    player_id = IntegerField(null=True)         # whose play it is
    player = TextField(null=True)               # as the NBA shortens it, 'V. Wembanyama'
    players = ArrayField(IntegerField, default=list, index=False)   # everyone in it
    words = TextField()                         # what happened, without the player's name
    note = TextField(null=True)
    made = BooleanField(null=True)              # a shot's or a free throw's
    points = SmallIntegerField(default=0)
    home_score = SmallIntegerField()            # after it
    away_score = SmallIntegerField()

    class Meta:
        table_name = "game_plays"
        schema = "nba"
        primary_key = CompositeKey("game_id", "play_id")
