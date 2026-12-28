-- Migration 0096: how long requests took so far, as our own metrics have it (the Backboard row "Our own metrics system",
-- step 4).
--
-- From this deploy on, each request that the api answers is a point of the metric api.request, and each timing that a
-- browser sends back is one of browser.trip. The Latency page reads those from data-platform's next deploy on. So that it
-- doesn't start empty, this copies the 30 days that ops.request_timings and ops.browser_timings hold, as points and as
-- daily totals. Both are as the proxy would have written them (its internal/store/days.go cuts the buckets).
--
-- A browser's timing comes over if it names a request of ours. Anybody could send one with a key of their own making.
-- What nobody noted back then stays out: who asked, and from which desk. So does ops.optimizer_shadows, which kept only
-- the questions that the features service failed to answer and never how many it did.
-- The api goes on writing the two old tables until the points have stood beside them for a day. A later migration drops them.

SET LOCAL lock_timeout = '5s';

SELECT ops.metric_points_day(current_date - back) FROM generate_series(0, 29) AS back;

INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value, labels, why, detail)
SELECT (started_at AT TIME ZONE 'UTC')::date, md5('api.request ' || id)::uuid, started_at, 'backend', 'api.request',
       method || ' ' || route,
       CASE WHEN status_code < 400 THEN 'ok' WHEN status_code < 500 THEN 'refused' ELSE 'failed' END, duration_ms,
       jsonb_build_object('status', status_code::text),
       CASE WHEN status_code >= 400 THEN 'answered ' || status_code END,
       jsonb_strip_nulls(jsonb_build_object('parts', parts, 'calls', calls, 'network', network, 'new_connections', new_connections,
                                            'wire', wire, 'trace_id', trace_id, 'version', version, 'key', request_key))
FROM ops.request_timings
WHERE started_at >= (current_date - 29)::timestamp AT TIME ZONE 'UTC'
ON CONFLICT DO NOTHING;

INSERT INTO ops.metric_points (day, id, at, service, metric, subject, outcome, value, labels, detail)
SELECT (received_at AT TIME ZONE 'UTC')::date, md5('browser.trip ' || request_key)::uuid, received_at, 'backend', 'browser.trip',
       '', 'ok', transit_ms, jsonb_strip_nulls(jsonb_build_object('protocol', protocol)),
       jsonb_build_object('key', request_key, 'setup', setup_ms, 'queued', queued_ms)
FROM ops.browser_timings
WHERE received_at >= (current_date - 29)::timestamp AT TIME ZONE 'UTC'
    AND request_key IN (SELECT request_key FROM ops.request_timings)
ON CONFLICT DO NOTHING;

INSERT INTO ops.metric_days (day, service, metric, subject, points, ok, refused, failed, "values", total, longest, buckets)
SELECT day, 'backend', metric, subject, sum(n), sum(ok), sum(refused), sum(failed), sum(n), sum(total), max(longest),
       jsonb_object_agg(bucket, n)
FROM (
    SELECT day, metric, subject,
           CASE WHEN value <= 0 THEN '0' ELSE 'b' || floor(log(2::numeric, value::numeric) * 8)::int END AS bucket,
           sum(n) AS n, sum(ok) AS ok, sum(refused) AS refused, sum(failed) AS failed, sum(value * n) AS total, max(value) AS longest
    FROM (
        -- Each length once, so that the slow logarithm is asked a few thousand times and not a million
        SELECT day, metric, subject, value, count(*) AS n, count(*) FILTER (WHERE outcome = 'ok') AS ok,
               count(*) FILTER (WHERE outcome = 'refused') AS refused, count(*) FILTER (WHERE outcome = 'failed') AS failed
        FROM ops.metric_points
        WHERE service = 'backend' AND metric IN ('api.request', 'browser.trip')
        GROUP BY day, metric, subject, value
    ) AS by_length
    GROUP BY day, metric, subject, bucket
) AS by_size
GROUP BY day, metric, subject
ON CONFLICT DO NOTHING;
