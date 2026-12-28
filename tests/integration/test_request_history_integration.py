"""Migration 0096 copies how long requests took, from ops.request_timings and ops.browser_timings to our own metrics' tables,
as services/request_metrics.py and services/browser_timings.py say it and the metrics proxy (the repo moxie) writes it."""

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR

pytestmark = pytest.mark.integration

TODAY = datetime.now(timezone.utc).date()
NOON = datetime.combine(TODAY, time(12), timezone.utc)
ROUTE = "/v1/players/{player_id}"


@pytest.fixture(autouse=True)
def empty():
    yield
    db.execute_sql("TRUNCATE ops.metric_points, ops.metric_days, ops.request_timings, ops.browser_timings")


def _took(ms: float, status: int = 200, at: datetime = NOON, **more) -> None:
    row = {"started_at": at, "service": "api", "method": "GET", "route": ROUTE, "status_code": status, "duration_ms": ms,
           "parts": {"db": ms}, "calls": {"db": 1}, **more}
    db.execute_sql(f"INSERT INTO ops.request_timings ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
                   [json.dumps(v) if isinstance(v, dict) else v for v in row.values()])


def _copy() -> None:
    for part in ("0096__request_history_as_points.rollback.sql", "0096__request_history_as_points.sql"):
        with db.atomic():
            db.execute_sql((Path(MIGRATIONS_DIR) / part).read_text().replace("%", "%%"))


def _points(metric: str) -> list[tuple]:
    return db.execute_sql("SELECT day, at, subject, outcome, value, stands_for, labels, why, detail FROM ops.metric_points "
                          "WHERE service = 'backend' AND metric = %s ORDER BY value", (metric,)).fetchall()


def test_a_request_becomes_a_point(integration_db):
    _took(12.5, network={"db.reply": 3.1}, new_connections={}, wire={"db": 2.2}, request_key="0f1a2b3c4d5e6f70", version="abc1234")
    _took(80, status=404)       # from before the phases, our own network and the key were noted
    _took(900, status=503)
    _copy()
    subject = f"GET {ROUTE}"
    assert _points("api.request") == [
        (TODAY, NOON, subject, "ok", 12.5, 1, {"status": "200"}, None,
         {"parts": {"db": 12.5}, "calls": {"db": 1}, "network": {"db.reply": 3.1}, "new_connections": {}, "wire": {"db": 2.2},
          "version": "abc1234", "key": "0f1a2b3c4d5e6f70"}),
        (TODAY, NOON, subject, "refused", 80, 1, {"status": "404"}, "answered 404", {"parts": {"db": 80}, "calls": {"db": 1}}),
        (TODAY, NOON, subject, "failed", 900, 1, {"status": "503"}, "answered 503", {"parts": {"db": 900}, "calls": {"db": 1}}),
    ]


def test_a_browser_s_timing_becomes_a_point(integration_db):
    for key in ("0f1a2b3c4d5e6f70", "1f1a2b3c4d5e6f70"):
        _took(80, request_key=key)
    _took(80)                   # from before there was a key
    db.execute_sql("INSERT INTO ops.browser_timings (request_key, received_at, setup_ms, transit_ms, queued_ms, protocol) VALUES "
                   "('0f1a2b3c4d5e6f70', %s, 0, 61, 1.5, 'h2'), ('1f1a2b3c4d5e6f70', %s, 30, 90, 0, NULL), "
                   "('a made-up key', %s, 0, 5, 0, NULL)", (NOON, NOON, NOON))
    _copy()
    assert _points("browser.trip") == [
        (TODAY, NOON, "", "ok", 61, 1, {"protocol": "h2"}, None, {"key": "0f1a2b3c4d5e6f70", "setup": 0, "queued": 1.5}),
        (TODAY, NOON, "", "ok", 90, 1, {}, None, {"key": "1f1a2b3c4d5e6f70", "setup": 30, "queued": 0}),
    ]


def test_a_day_s_totals(integration_db):
    for ms, status in ((0, 200), (3, 200), (3, 404), (8, 500)):
        _took(ms, status)
    _took(8, at=NOON - timedelta(days=1))
    _took(8, at=NOON - timedelta(days=30))      # a point is kept no longer than that
    _copy()
    rows = db.execute_sql('SELECT day, metric, subject, points, ok, refused, failed, "values", total, longest, buckets '
                          'FROM ops.metric_days ORDER BY day').fetchall()
    # The proxy's buckets: floor(log2(value) * 8), and "0" for nothing
    assert rows == [
        (TODAY - timedelta(days=1), "api.request", f"GET {ROUTE}", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
        (TODAY, "api.request", f"GET {ROUTE}", 4, 2, 1, 1, 4, 14, 8, {"0": 1, "b12": 2, "b24": 1}),
    ]
