"""Migration 0094 copies what the data checks found, from nba.data_quality_* to our own metrics' tables, as the metrics
proxy (the repo moxie) would have written it; and what 0093's clean-up lets go of."""

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from peewee import PeeweeException

from db.base import db
from db.migrate import MIGRATIONS_DIR

pytestmark = pytest.mark.integration

TODAY = datetime.now(timezone.utc).date()


@pytest.fixture(autouse=True)
def empty():
    yield
    db.execute_sql("TRUNCATE ops.metric_points, ops.metric_days, nba.data_quality_runs CASCADE")


def _ran(day: date, checks: list[tuple], ended: time = time(11, 0)) -> UUID:
    """A run of the checks as data-platform kept it: UTC without a zone, and each check stamped as it ended."""
    run, at = uuid4(), datetime.combine(day, ended)
    db.execute_sql(
        "INSERT INTO nba.data_quality_runs (id, status, triggered_by, started_at, completed_at, total_checks, passed_checks, "
        "failed_checks, created_at, updated_at) VALUES (%s, 'success', 'cron', %s, %s, 0, 0, 0, %s, %s)", (run, at, at, at, at))
    for name, status, failures, message, ms in checks:
        db.execute_sql(
            "INSERT INTO nba.data_quality_checks (run_id, check_name, status, severity, failures, message, details_json, "
            "duration_ms, created_at) VALUES (%s, %s, %s, 'critical', %s, %s, %s, %s, %s)",
            (run, name, status, failures, message, '{"sample": [{"player": "Victor Wembanyama"}]}' if failures else None, ms,
             at + timedelta(milliseconds=ms)))
    return run


def _copy() -> None:
    for part in ("0094__quality_history_as_points.rollback.sql", "0094__quality_history_as_points.sql"):
        with db.atomic():
            db.execute_sql((Path(MIGRATIONS_DIR) / part).read_text().replace("%", "%%"))


def test_a_run_becomes_a_point_for_each_check(integration_db):
    run = _ran(TODAY, [("ids_agree", "passed", 0, None, 40), ("rows_agree", "failed", 3, "Rows disagree", 1500),
                       ("breaks", "error", 1, "relation nba.x does not exist", 2)])
    _copy()
    points = {row[0]: row[1:] for row in db.execute_sql(
        "SELECT subject, at, outcome, value, stands_for, labels, why, detail FROM ops.metric_points "
        "WHERE service = 'data-platform' AND metric = 'quality.check'").fetchall()}
    at, of = datetime.combine(TODAY, time(11, 0), timezone.utc), {"run": str(run), "by": "cron"}
    assert points == {
        "ids_agree": (at, "ok", 0, 1, of, None, {"ms": 40}),
        "rows_agree": (at, "failed", 3, 1, of, "Rows disagree", {"ms": 1500}),
        "breaks": (at, "failed", None, 1, {**of, "broke": "yes"}, "the check itself broke", {"ms": 2}),
    }


def test_points_go_back_thirty_days_and_totals_to_the_start(integration_db):
    for back in (0, 29, 30, 200):
        _ran(TODAY - timedelta(days=back), [("rows_agree", "failed", 8, "Rows disagree", 1)])
    _copy()
    days = [row[0] for row in db.execute_sql("SELECT day FROM ops.metric_points ORDER BY day").fetchall()]
    assert days == [TODAY - timedelta(days=29), TODAY]
    assert db.execute_sql("SELECT count(*) FROM ops.metric_days").fetchone()[0] == 4


def test_a_day_s_totals(integration_db):
    for failures in (0, 3, 3, 8):
        _ran(TODAY, [("rows_agree", "failed" if failures else "passed", failures, "Rows disagree" if failures else None, 1)])
    _ran(TODAY, [("rows_agree", "error", 1, "it broke", 1)])
    _copy()
    row = db.execute_sql('SELECT points, ok, refused, failed, "values", total, longest, buckets FROM ops.metric_days').fetchall()
    # The proxy's buckets: floor(log2(value) * 8), and "0" for nothing wrong
    assert row == [(5, 1, 0, 4, 4, 14, 8, {"0": 1, "b12": 2, "b24": 1})]


def test_each_check_has_a_total_of_its_own_for_each_day(integration_db):
    yesterday = TODAY - timedelta(days=1)
    _ran(yesterday, [("ids_agree", "passed", 0, None, 1), ("rows_agree", "failed", 5, "Rows disagree", 1)], ended=time(23, 59))
    _ran(TODAY, [("ids_agree", "failed", 2, "Ids disagree", 1), ("rows_agree", "failed", 7, "Rows disagree", 1)], ended=time(0, 1))
    _ran(TODAY, [("rows_agree", "passed", 0, None, 1)])
    _copy()
    rows = db.execute_sql("SELECT day, subject, points, failed, total FROM ops.metric_days ORDER BY day, subject").fetchall()
    assert rows == [(yesterday, "ids_agree", 1, 0, 0), (yesterday, "rows_agree", 1, 1, 5),
                    (TODAY, "ids_agree", 1, 1, 2), (TODAY, "rows_agree", 2, 1, 7)]


def test_only_days_older_than_thirty_are_dropped(integration_db):
    old, kept = TODAY - timedelta(days=31), TODAY - timedelta(days=30)
    db.execute_sql("SELECT ops.metric_points_drop(%s)", (kept,))        # what a run of these tests on another day left
    for day in (old, kept):
        db.execute_sql("SELECT ops.metric_points_day(%s)", (day,))
    with pytest.raises(PeeweeException, match="last 30 days are kept"), db.atomic():
        db.execute_sql("SELECT ops.metric_points_drop(%s)", (kept + timedelta(days=1),))
    assert db.execute_sql("SELECT ops.metric_points_drop(%s)", (kept,)).fetchone()[0] == 1
    left = {row[0] for row in db.execute_sql(
        "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'ops.metric_points'::regclass").fetchall()}
    assert f"ops.metric_points_{old:%Y%m%d}" not in left and f"ops.metric_points_{kept:%Y%m%d}" in left
