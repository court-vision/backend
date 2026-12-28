-- Migration 0094: what the data checks found so far, as our own metrics have it (the Backboard row "Our own metrics
-- system", step 2).
--
-- From data-platform's next deploy on, each data check is a point of the metric quality.check, and the Quality pages read
-- those. So that the pages don't start empty, this copies what nba.data_quality_runs and nba.data_quality_checks hold: the
-- last 30 days as points (a point is kept no longer), and all of it as daily totals, which are kept for good. Both are as
-- the proxy would have written them, and this is the one time that anything but the proxy writes there.
--
-- The rows that a failed check kept as a sample stay behind: they name players, and a point holds ids.
-- The two tables stay until the pages have read the points for a week. A later migration drops them.

SET LOCAL lock_timeout = '5s';

SELECT ops.metric_points_day(current_date - back) FROM generate_series(0, 29) AS back;

CREATE TEMP TABLE found ON COMMIT DROP AS
SELECT DISTINCT ON (c.run_id, c.check_name)
       (c.created_at AT TIME ZONE 'UTC') - make_interval(secs => coalesce(c.duration_ms, 0) / 1000.0) AS at,
       c.run_id, r.triggered_by, c.check_name, c.status, c.message, c.duration_ms,
       CASE WHEN c.status = 'error' THEN NULL ELSE c.failures END AS wrong
FROM nba.data_quality_checks c
JOIN nba.data_quality_runs r ON r.id = c.run_id
ORDER BY c.run_id, c.check_name, c.id;

INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value, labels, why, detail)
SELECT (at AT TIME ZONE 'UTC')::date, md5(run_id::text || ' ' || check_name)::uuid, at, 'data-platform', 'quality.check',
       check_name, CASE status WHEN 'passed' THEN 'ok' ELSE 'failed' END, wrong,
       jsonb_build_object('run', run_id, 'by', triggered_by)
           || CASE status WHEN 'error' THEN '{"broke": "yes"}'::jsonb ELSE '{}'::jsonb END,
       CASE status WHEN 'passed' THEN NULL WHEN 'error' THEN 'the check itself broke' ELSE message END,
       jsonb_build_object('ms', duration_ms)
FROM found
WHERE at >= (current_date - 29)::timestamp AT TIME ZONE 'UTC'
ON CONFLICT DO NOTHING;

-- The buckets as the proxy cuts them (its internal/store/days.go): "0" for nothing wrong, else eight for each doubling
INSERT INTO ops.metric_days (day, service, metric, subject, points, ok, refused, failed, "values", total, longest, buckets)
SELECT day, 'data-platform', 'quality.check', check_name, sum(n), sum(ok), 0, sum(failed), sum(valued), sum(total), max(longest),
       coalesce(jsonb_object_agg(bucket, valued) FILTER (WHERE bucket IS NOT NULL), '{}')
FROM (
    SELECT (at AT TIME ZONE 'UTC')::date AS day, check_name,
           CASE WHEN wrong IS NULL THEN NULL
                WHEN wrong <= 0 THEN '0'
                ELSE 'b' || floor(log(2::numeric, wrong::numeric) * 8)::int
           END AS bucket,
           count(*) AS n, count(*) FILTER (WHERE status = 'passed') AS ok, count(*) FILTER (WHERE status <> 'passed') AS failed,
           count(wrong) AS valued, coalesce(sum(wrong), 0) AS total, max(wrong) AS longest
    FROM found
    GROUP BY 1, 2, 3
) AS by_size
GROUP BY day, check_name
ON CONFLICT DO NOTHING;
