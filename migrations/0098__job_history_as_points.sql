-- Migration 0098: the runs of gofer's jobs so far, as our own metrics have them, and their old table goes (the Backboard
-- row "Our own metrics system", step 3).
--
-- gofer sends each run of a job straight to the metrics proxy, as a point of the metric job.run, and data-platform reads
-- them there. Neither knows nba.cron_job_runs any more. This keeps its history: the last week as points, which is as far
-- back as the timeline on the ops dashboard looks, and all of it as daily totals, which are kept for good. Both are as
-- the proxy would have written them (its internal/store/days.go cuts the buckets).
--
-- data-platform sent a point beside each row from step 2 on, at the very moment that the row has. So a row gets a point here
-- only where there is none: before that, and where one was lost on its way. The totals are counted from the rows, which
-- have every run.
-- What a run was answered and the words of its error stay behind: a point holds fixed words.
--
-- Five more tables go with it, which nothing writes any more. The history of two of the three timing tables went over in
-- 0096, which leaves out ops.optimizer_shadows, and that of the data checks in 0094, which leaves out the rows that a
-- failed check found. Both of these end here.

SET LOCAL lock_timeout = '5s';

SELECT ops.metric_points_day(current_date - back) FROM generate_series(0, 7) AS back;

INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value, labels, why, detail)
SELECT triggered_at::date, md5('job.run ' || id)::uuid, triggered_at AT TIME ZONE 'UTC', 'data-platform', 'job.run', job_name,
       CASE result WHEN 'success' THEN 'ok' ELSE 'failed' END, duration_ms,
       CASE WHEN http_status IS NOT NULL THEN jsonb_build_object('status', http_status::text) ELSE '{}'::jsonb END,
       CASE WHEN result = 'success' THEN NULL
            WHEN http_status IS NULL THEN 'no answer'
            WHEN http_status >= 400 THEN 'answered ' || http_status
            ELSE 'answered that it failed'
       END,
       CASE WHEN attempts > 1 THEN jsonb_build_object('tries', attempts) END
FROM nba.cron_job_runs AS run
WHERE triggered_at >= current_date - 7 AND NOT EXISTS (
    SELECT FROM ops.metric_points AS point
    WHERE point.day = run.triggered_at::date AND point.service = 'data-platform' AND point.metric = 'job.run'
      AND point.subject = run.job_name AND point.at = run.triggered_at AT TIME ZONE 'UTC'
)
ON CONFLICT DO NOTHING;

INSERT INTO ops.metric_days (day, service, metric, subject, points, ok, refused, failed, "values", total, longest, buckets)
SELECT day, 'data-platform', 'job.run', job_name, sum(n), sum(ok), 0, sum(n) - sum(ok), sum(n), sum(total), max(longest),
       jsonb_object_agg(bucket, n)
FROM (
    SELECT day, job_name, CASE WHEN duration_ms <= 0 THEN '0' ELSE 'b' || floor(log(2::numeric, duration_ms::numeric) * 8)::int END AS bucket,
           sum(n) AS n, sum(ok) AS ok, sum(duration_ms::bigint * n) AS total, max(duration_ms) AS longest
    FROM (
        -- Each length once, so that the slow logarithm is asked a few thousand times and not a million
        SELECT triggered_at::date AS day, job_name, duration_ms, count(*) AS n, count(*) FILTER (WHERE result = 'success') AS ok
        FROM nba.cron_job_runs
        GROUP BY 1, 2, 3
    ) AS by_length
    GROUP BY day, job_name, bucket
) AS by_size
GROUP BY day, job_name
ON CONFLICT (day, service, metric, subject) DO UPDATE
SET points = excluded.points, ok = excluded.ok, refused = excluded.refused, failed = excluded.failed, "values" = excluded."values",
    total = excluded.total, longest = excluded.longest, buckets = excluded.buckets;

DROP TABLE nba.cron_job_runs;
DROP TABLE ops.request_timings, ops.browser_timings, ops.optimizer_shadows;
DROP TABLE nba.data_quality_checks, nba.data_quality_runs;
