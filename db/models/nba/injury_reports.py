"""
nba.injury_reports and nba.injury_report_lines (migration 0084): the NBA's
official injury report as it stood at 5:30 PM ET, one a day, back to October
2019.

For replaying past seasons through the pricing engine: what was known of who
would play. A report lists that night's games and the next day's, so the line
with `report_day` = `game_date` is what was known at lineup time, and the one
a day earlier what a morning knew.

Not the live log: what each source says as it changes is
nba.availability_reports, and nothing live reads these. data-platform's
`injury_report_history` pipeline writes them, a season at a time.

Mirrored byte-for-byte between backend and data-platform
(scripts/check_backend_mirror.py).
"""

from datetime import datetime, timezone

from peewee import CharField, CompositeKey, DateField, ForeignKeyField, IntegerField, TextField
from playhouse.postgres_ext import BinaryJSONField, DateTimeTZField

from db.base import BaseModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class InjuryReport(BaseModel):
    report_day = DateField(primary_key=True)            # the Eastern day it was published
    state = CharField(max_length=8)                     # read | missing (none published) | unread (another layout)
    issued_at = DateTimeTZField(null=True)              # the report's own stamp
    not_filed = BinaryJSONField(index=False, default=list)      # [[game date, team], ...]: no word from them yet
    unread_rows = IntegerField(default=0)               # rows that made no sense
    created_at = DateTimeTZField(default=_now)

    class Meta:
        table_name = "injury_reports"
        schema = "nba"


class InjuryReportLine(BaseModel):
    report = ForeignKeyField(InjuryReport, column_name="report_day", backref="lines", on_delete="CASCADE")
    game_date = DateField()
    team = CharField(max_length=3)
    listed_as = CharField(max_length=100)               # "Wembanyama, Victor"
    player_id = IntegerField(null=True)                 # None: nobody we know by that name
    status = CharField(max_length=12)                   # out | doubtful | questionable | probable | available
    reason = TextField(null=True)

    class Meta:
        table_name = "injury_report_lines"
        schema = "nba"
        primary_key = CompositeKey("report", "game_date", "team", "listed_as")
