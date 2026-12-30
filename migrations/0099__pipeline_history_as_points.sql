-- Migration 0099: the runs of the pipelines so far, as our own metrics have them (the Backboard row "Move pipeline run
-- decisions into Restate", step 1).
--
-- data-platform sends each run that ended as a point of the metric pipeline.run since Dec 28, and from its next deploy on
-- the ops dashboard reads the runs there. So that its pages don't start empty, this copies from nba.pipeline_runs what they
-- can show: the newest 200 runs of each pipeline, from the 30 days that a point is kept for, and all of it as daily totals,
-- which are kept for good. Both are as the proxy would have written them (its internal/store/days.go cuts the buckets).
--
-- The copy ends where data-platform's own points begin. That one day is counted from the rows, which have all of it. Its
-- own points of runs that worked are given what they lacked until now: the run's id and how many records it wrote.
--
-- Of an error only its kind comes over: a point holds fixed words. A run that a deploy cut off is left out: nobody knows
-- when it ended, and its pipeline ran again.
-- The table stays. It still decides what has to run tonight, and goes with a later step.

SET LOCAL lock_timeout = '5s';
SET LOCAL TIME ZONE 'UTC';     -- which started_at is in: it has no zone of its own, and completed_at has

SELECT ops.metric_points_day(current_date - back) FROM generate_series(0, 29) AS back;

CREATE TEMP TABLE ended ON COMMIT DROP AS
SELECT id, pipeline_name, completed_at, greatest(extract(epoch FROM completed_at - started_at) * 1000, 0)::float8 AS ms,
       CASE WHEN status = 'success' THEN 'ok' WHEN error_message LIKE 'DataNotReady:%' THEN 'refused' ELSE 'failed' END AS outcome,
       records_processed, substring(error_message FROM '^([A-Za-z_][A-Za-z0-9_]*): ') AS kind,
       row_number() OVER (PARTITION BY pipeline_name ORDER BY completed_at DESC) AS newest,
       (SELECT coalesce(min(at), 'infinity') FROM ops.metric_points
        WHERE service = 'data-platform' AND metric = 'pipeline.run') AS since
FROM nba.pipeline_runs
WHERE status IN ('success', 'failed') AND completed_at IS NOT NULL AND error_message IS DISTINCT FROM 'Interrupted by service restart';

-- A point is made as soon as its row is saved, and two runs of one pipeline never overlap
UPDATE ops.metric_points AS point
SET detail = jsonb_build_object('run', row.id::text, 'records', row.records_processed)
FROM ended AS row
WHERE point.service = 'data-platform' AND point.metric = 'pipeline.run' AND point.outcome = 'ok' AND point.detail IS NULL
    AND row.newest <= 200 AND row.outcome = 'ok' AND row.pipeline_name = point.subject
    AND point.at >= row.completed_at AND point.at < row.completed_at + interval '1 second';

INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value, why, detail)
SELECT (completed_at AT TIME ZONE 'UTC')::date, md5('pipeline.run ' || id)::uuid, completed_at, 'data-platform', 'pipeline.run',
       pipeline_name, outcome, ms,
       CASE outcome WHEN 'refused' THEN 'its source isn''t in yet' WHEN 'failed' THEN coalesce(kind, 'it failed') END,
       jsonb_build_object('run', id::text) || CASE WHEN outcome = 'ok' THEN jsonb_build_object('records', records_processed) ELSE '{}' END
FROM ended
WHERE newest <= 200 AND completed_at >= (current_date - 29)::timestamp AT TIME ZONE 'UTC' AND completed_at < since
    -- The row of data-platform's first point is a little older than that point
    AND NOT EXISTS (SELECT FROM ops.metric_points AS own WHERE own.service = 'data-platform' AND own.metric = 'pipeline.run'
                        AND own.detail->>'run' = ended.id::text)
ON CONFLICT DO NOTHING;

INSERT INTO ops.metric_days (day, service, metric, subject, points, ok, refused, failed, "values", total, longest, buckets)
SELECT day, 'data-platform', 'pipeline.run', pipeline_name, sum(n), sum(ok), sum(refused), sum(failed), sum(n), sum(total),
       max(longest), jsonb_object_agg(bucket, n)
FROM (
    SELECT (completed_at AT TIME ZONE 'UTC')::date AS day, pipeline_name,
           CASE WHEN ms <= 0 THEN '0' ELSE 'b' || floor(ln(ms) / ln(2::float8) * 8)::int END AS bucket,
           count(*) AS n, count(*) FILTER (WHERE outcome = 'ok') AS ok, count(*) FILTER (WHERE outcome = 'refused') AS refused,
           count(*) FILTER (WHERE outcome = 'failed') AS failed, sum(ms) AS total, max(ms) AS longest
    FROM ended
    WHERE (completed_at AT TIME ZONE 'UTC')::date <= since AT TIME ZONE 'UTC'
    GROUP BY 1, 2, 3
) AS by_size
GROUP BY day, pipeline_name
ON CONFLICT (day, service, metric, subject) DO UPDATE
SET points = excluded.points, ok = excluded.ok, refused = excluded.refused, failed = excluded.failed, "values" = excluded."values",
    total = excluded.total, longest = excluded.longest, buckets = excluded.buckets;
