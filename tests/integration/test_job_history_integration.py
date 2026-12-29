"""Migration 0098 copies the runs of gofer's jobs from nba.cron_job_runs to our own metrics' tables, as data-platform sent them
beside the rows and the metrics proxy (the repo moxie) writes them, and drops the table. The
three timing tables and the two of the data checks go with it."""

import uuid
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR

pytestmark = pytest.mark.integration

TODAY = datetime.now(timezone.utc).date()
NOON = datetime.combine(TODAY, time(12))        # as the table has it: UTC, and no zone
DAY = timedelta(days=1)
GONE = ("nba.cron_job_runs", "ops.request_timings", "ops.browser_timings", "ops.optimizer_shadows", "nba.data_quality_checks",
        "nba.data_quality_runs")


def _run(part: str) -> None:
    with db.atomic():
        db.execute_sql((Path(MIGRATIONS_DIR) / f"0098__job_history_as_points{part}.sql").read_text().replace("%", "%%"))


@pytest.fixture(autouse=True)
def table(integration_db):
    _run(".rollback")
    yield
    db.execute_sql(f"DROP TABLE IF EXISTS {', '.join(GONE)}")
    db.execute_sql("TRUNCATE ops.metric_points, ops.metric_days")


def _ran(at: datetime, ms: int = 300, status: int | None = 200, result: str = "success", tries: int = 1, job: str = "news") -> None:
    db.execute_sql("INSERT INTO nba.cron_job_runs VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'its error', 'its body')",
                   (str(uuid.uuid4()), job, at, at, ms, result, status, tries))


def _sent(at: datetime, ms: float = 300) -> None:
    """The point that data-platform sent beside a row, and the day's total as the proxy kept it."""
    db.execute_sql("SELECT ops.metric_points_day(%s)", (at.date(),))
    db.execute_sql("INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value) VALUES "
                   "(%s, %s, %s, 'data-platform', 'job.run', 'news', 'ok', %s)", (at.date(), str(uuid.uuid4()), at.replace(tzinfo=timezone.utc), ms))
    db.execute_sql("INSERT INTO ops.metric_days VALUES (%s, 'data-platform', 'job.run', 'news', 1, 1, 0, 0, 1, %s, %s, '{\"b65\": 1}') "
                   "ON CONFLICT DO NOTHING", (at.date(), ms, ms))


def _points() -> list[tuple]:
    return db.execute_sql("SELECT at, outcome, value, labels, why, detail FROM ops.metric_points "
                          "WHERE service = 'data-platform' AND metric = 'job.run' ORDER BY at, value").fetchall()


def _days() -> list[tuple]:
    return db.execute_sql('SELECT day, subject, points, ok, refused, failed, "values", total, longest, buckets '
                          "FROM ops.metric_days ORDER BY day, subject").fetchall()


def test_a_run_becomes_a_point():
    _ran(NOON, 100)
    _ran(NOON, 200, status=503, result="failure", tries=3)
    _ran(NOON, 300, status=None, result="failure")
    _ran(NOON, 400, status=200, result="failure")
    _run("")
    at = NOON.replace(tzinfo=timezone.utc)
    assert _points() == [
        (at, "ok", 100, {"status": "200"}, None, None),
        (at, "failed", 200, {"status": "503"}, "answered 503", {"tries": 3}),
        (at, "failed", 300, {}, "no answer", None),
        (at, "failed", 400, {"status": "200"}, "answered that it failed", None),
    ]
    for table in GONE:
        assert db.execute_sql("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)


def test_a_day_s_totals_and_how_far_back_the_points_go():
    for ms, result in ((0, "success"), (3, "success"), (3, "failure"), (8, "success")):
        _ran(NOON, ms, result=result)
    _ran(NOON, 8, job="availability")
    _ran(NOON - 8 * DAY, 8)             # further back than the timeline looks
    _ran(NOON - 90 * DAY, 8)            # further back than a point is kept
    _run("")
    assert [point[0].date() for point in _points()] == [TODAY] * 5
    # The proxy's buckets: floor(log2(value) * 8), and "0" for nothing
    assert _days() == [
        (TODAY - 90 * DAY, "news", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
        (TODAY - 8 * DAY, "news", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
        (TODAY, "availability", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
        (TODAY, "news", 4, 3, 0, 1, 4, 14, 8, {"0": 1, "b12": 2, "b24": 1}),
    ]


def test_a_run_that_has_a_point_is_not_counted_twice_and_one_that_has_none_is_not_lost():
    """From one noon on data-platform sent a point beside each row. That day's total had only what came after, and now and
    then a point got lost on its way: here an hour after the first, and all of the last day."""
    began, hour = NOON - 2 * DAY + timedelta(microseconds=123456), timedelta(hours=1)
    for at in (began, began + DAY):
        _ran(at)
        _sent(at)
    for at in (began - hour, began + hour, began + 2 * DAY):
        _ran(at, 8)
    _run("")
    assert [(point[0].replace(tzinfo=None), point[2]) for point in _points()] == [
        (began - hour, 8), (began, 300), (began + hour, 8), (began + DAY, 300), (began + 2 * DAY, 8)]
    assert [day[:3] + day[7:9] for day in _days()] == [
        (began.date(), "news", 3, 316, 300),
        ((began + DAY).date(), "news", 1, 300, 300),
        ((began + 2 * DAY).date(), "news", 1, 8, 8),
    ]
