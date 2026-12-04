"""
One Rust optimizer shadow comparison (migrations/0060__optimizer_shadows.sql).

Written in batches by services/optimizer_shadows.py from the comparisons
services/optimizer_client.py logs; read by data-platform's Latency page.
"""

from peewee import BigAutoField, DateTimeField, FloatField, TextField
from playhouse.postgres_ext import BinaryJSONField

from db.base import BaseModel


class OptimizerShadow(BaseModel):
    id = BigAutoField()
    at = DateTimeField()
    endpoint = TextField()  # stream_plan | stream_line | trades_find
    outcome = TextField()  # same | tie | mismatch | failed | skipped
    answered = TextField(default="python")  # python | rust: whose answer the user got
    fields = BinaryJSONField(default=list)  # what differed
    python_ms = FloatField(null=True)
    rust_ms = FloatField(null=True)  # the api's round trip to the service
    service_ms = FloatField(null=True)  # the service's own time
    error = TextField(null=True)  # a failure's exception type
    context = BinaryJSONField(default=dict)  # caller, league_id, team_id, window
    detail = BinaryJSONField(default=dict)  # the rest of the log line
    version = TextField(null=True)

    class Meta:
        table_name = "optimizer_shadows"
        schema = "ops"
