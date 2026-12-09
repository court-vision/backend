DROP TABLE IF EXISTS ops.browser_timings;

ALTER TABLE ops.request_timings
    DROP COLUMN IF EXISTS request_key,
    DROP COLUMN IF EXISTS wire;
