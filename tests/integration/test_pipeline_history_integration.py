"""Migration 0099 copies the pipelines' runs from nba.pipeline_runs to our own metrics' tables, as data-platform sends them
(its services/ops_checks.py) and the metrics proxy (the repo moxie) writes them. The table stays."""

import uuid
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from db.base import db
from db.migrate import MIGRATIONS_DIR

pytestmark = pytest.mark.integration

TODAY = datetime.now(timezone.utc).date()
NOON = datetime.combine(TODAY, time(12), timezone.utc)
DAY = timedelta(days=1)


def _run(part: str = "") -> None:
    with db.atomic():
        db.execute_sql((Path(MIGRATIONS_DIR) / f"0099__pipeline_history_as_points{part}.sql").read_text().replace("%", "%%"))


@pytest.fixture(autouse=True)
def tables(integration_db):
    yield
    db.execute_sql("TRUNCATE nba.pipeline_runs, ops.metric_points, ops.metric_days")


def _ran(ended: datetime | None, ms: int = 300, error: str | None = None, records: int = 7, pipeline: str = "news_feed",
         status: str | None = None) -> str:
    run = str(uuid.uuid4())
    db.execute_sql("INSERT INTO nba.pipeline_runs VALUES (%s, %s, %s, %s, %s, %s, %s)",
                   (run, pipeline, (ended or NOON) - timedelta(milliseconds=ms), ended, status or ("failed" if error else "success"),
                    records, error))
    return run


def _sent(at: datetime, ms: float = 300, outcome: str = "ok", detail: str | None = None) -> None:
    """The point that data-platform sent of a run, and the day's total as the proxy kept it."""
    db.execute_sql("SELECT ops.metric_points_day(%s)", (at.date(),))
    db.execute_sql("INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value, detail) VALUES "
                   "(%s, %s, %s, 'data-platform', 'pipeline.run', 'news_feed', %s, %s, %s)",
                   (at.date(), str(uuid.uuid4()), at, outcome, ms, detail))
    db.execute_sql("INSERT INTO ops.metric_days VALUES (%s, 'data-platform', 'pipeline.run', 'news_feed', 1, 1, 0, 0, 1, %s, %s, "
                   "'{\"b65\": 1}') ON CONFLICT DO NOTHING", (at.date(), ms, ms))


def _points() -> list[tuple]:
    return db.execute_sql("SELECT at, outcome, value, why, detail FROM ops.metric_points "
                          "WHERE service = 'data-platform' AND metric = 'pipeline.run' ORDER BY at, value").fetchall()


def _days() -> list[tuple]:
    return db.execute_sql('SELECT day, subject, points, ok, refused, failed, "values", total, longest, buckets '
                          "FROM ops.metric_days ORDER BY day, subject").fetchall()


def test_a_run_becomes_a_point():
    worked = _ran(NOON, 100)
    broke = _ran(NOON, 200, "HTTPError: 503 for https://example.com/a?token=x")
    odd = _ran(NOON, 300, "the league's page: gone")
    early = _ran(NOON, 400, "DataNotReady: the box scores aren't in")
    _run()
    assert _points() == [
        (NOON, "ok", 100, None, {"run": worked, "records": 7}),
        (NOON, "failed", 200, "HTTPError", {"run": broke}),
        (NOON, "failed", 300, "it failed", {"run": odd}),
        (NOON, "refused", 400, "its source isn't in yet", {"run": early}),
    ]
    assert db.execute_sql("SELECT count(*) FROM nba.pipeline_runs").fetchone() == (4,)


def test_a_run_that_never_ended_is_none():
    _ran(None, status="running")
    _ran(NOON, error="Interrupted by service restart")
    _run()
    assert (_points(), _days()) == ([], [])


def test_a_day_s_totals_and_how_far_back_the_points_go():
    for ms, error in ((0, None), (3, None), (3, "KeyError: 'x'"), (8, "DataNotReady: no")):
        _ran(NOON, ms, error)
    _ran(NOON, 8, pipeline="team_stats")
    _ran(NOON - 29 * DAY, 8)
    _ran(NOON - 90 * DAY, 8)            # further back than a point is kept
    _run()
    assert [point[0].date() for point in _points()] == [TODAY - 29 * DAY] + [TODAY] * 5
    # The proxy's buckets: floor(log2(value) * 8), and "0" for nothing
    assert _days() == [
        (TODAY - 90 * DAY, "news_feed", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
        (TODAY - 29 * DAY, "news_feed", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
        (TODAY, "news_feed", 4, 2, 1, 1, 4, 14, 8, {"0": 1, "b12": 2, "b24": 1}),
        (TODAY, "team_stats", 1, 1, 0, 0, 1, 8, 8, {"b24": 1}),
    ]


def test_a_pipeline_that_runs_all_day_brings_its_newest_200():
    for minutes in range(203):
        _ran(NOON - timedelta(minutes=minutes))
    _ran(NOON - DAY, pipeline="team_stats")
    _run()
    assert [at for at, *_ in _points()] == [NOON - DAY] + [NOON - timedelta(minutes=minutes) for minutes in reversed(range(200))]
    assert [day[:3] for day in _days()] == [(TODAY - DAY, "team_stats", 1), (TODAY, "news_feed", 203)]


def test_what_data_platform_sent_itself_is_kept_and_given_the_run_it_was_of():
    """From one noon on it sent a point as each row was saved. That day's total had only what came after."""
    began, saved = NOON - 2 * DAY, timedelta(milliseconds=4)
    before = _ran(began - timedelta(hours=1), 8)
    first = _ran(began)
    _sent(began + saved)
    _ran(began + DAY, error="KeyError: 'x'")
    _sent(began + DAY + saved, outcome="failed", detail='{"run": "its own"}')
    _ran(began + DAY + timedelta(seconds=5))        # its point was lost
    _sent(began + DAY + timedelta(seconds=9))       # and this one's row isn't near
    _run()
    assert [(at, detail) for at, _, _, _, detail in _points()] == [
        (began - timedelta(hours=1), {"run": before, "records": 7}),
        (began + saved, {"run": first, "records": 7}),
        (began + DAY + saved, {"run": "its own"}),
        (began + DAY + timedelta(seconds=9), None),
    ]
    assert [day[:3] + day[7:9] for day in _days()] == [
        (began.date(), "news_feed", 2, 308, 300),
        ((began + DAY).date(), "news_feed", 1, 300, 300),
    ]


def test_the_rollback_takes_back_only_the_copies():
    _ran(NOON - DAY, 8)
    _ran(NOON)
    _sent(NOON)
    _run()
    assert len(_points()) == 2
    _run(".rollback")
    assert [point[0] for point in _points()] == [NOON]
