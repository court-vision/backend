"""
nba.news_claims (migration 0062): what a decision model read a stored news
item as saying about a player's next game.

data-platform's news-claims pipeline writes one row per (item, player) it asked
about, whatever the answer was: a row is also the record that the item has been
read, so it is not asked (and paid for) twice. The answers are stored as given,
with no threshold applied: `states_status` is the model's probability that the
item gives the game a status at all, `status` the one it reads, `probabilities`
its probability for each of the five. What counts as a claim is the reader's
call, and can be drawn again from the stored numbers.

In shadow: nothing reads this table into a verdict. `blurb_status` is what the
resolver's own reader makes of the same text, kept beside the model's answer so
the two can be graded against the box score.

Mirrored byte-for-byte between backend and data-platform
(scripts/check_backend_mirror.py).
"""

from datetime import datetime, timezone

from peewee import BigAutoField, CharField, DateField, DateTimeField, DoubleField, ForeignKeyField, IntegerField, UUIDField
from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel
from cv_core.db.models.nba.news import NewsItem
from cv_core.db.models.nba.players import Player

CLAIM_STATUSES = ("out", "doubtful", "questionable", "probable", "available")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class NewsClaim(BaseModel):
    id = BigAutoField()
    news_item = ForeignKeyField(NewsItem, on_delete="CASCADE", backref="claims", column_name="news_item_id")
    player = ForeignKeyField(Player, on_delete="CASCADE", backref="news_claims", column_name="player_id")
    game_date = DateField()                        # the game the item was read against: his team's next at the time
    game_id = CharField(max_length=20)             # no FK, as in nba.availability_reports
    claimed_at = DateTimeField()                   # when the item said it: published_at, else fetched_at
    states_status = DoubleField(null=True)         # P(the item gives that game a status); null = refused
    status = CharField(max_length=12, null=True)   # the status it reads, at any states_status; null = refused
    confidence = DoubleField(null=True)            # how concentrated `probabilities` is, as the model gives it
    probabilities = BinaryJSONField(null=True)     # {"out": 0.91, "doubtful": 0.06, ...}
    blurb_status = CharField(max_length=12, null=True)   # the resolver's own reading of the same text
    model = CharField(max_length=64)               # the dated snapshot that answered
    input_tokens = IntegerField(default=0)
    cost_usd = DoubleField(default=0)              # what the call cost, as the provider reported it
    created_at = DateTimeField(default=_now)
    pipeline_run_id = UUIDField(null=True)

    class Meta:
        table_name = "news_claims"
        schema = "nba"
        indexes = ((("news_item", "player"), True),)
