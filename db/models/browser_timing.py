"""
The browser's own timing of one api request (migrations/0065__network_ours.sql).

Written by POST /v1/timings/browser (services/browser_timings.py), keyed by the
request's `request_key` in ops.request_timings; read by data-platform's Latency
page as the trip between the browser and the api.
"""

from peewee import DateTimeField, FloatField, SQL, TextField

from db.base import BaseModel


class BrowserTiming(BaseModel):
    request_key = TextField(primary_key=True)
    received_at = DateTimeField(constraints=[SQL("DEFAULT now()")])
    setup_ms = FloatField()
    transit_ms = FloatField()
    queued_ms = FloatField()
    protocol = TextField(null=True)

    class Meta:
        table_name = "browser_timings"
        schema = "ops"
