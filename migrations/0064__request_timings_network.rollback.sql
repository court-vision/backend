ALTER TABLE ops.request_timings
    DROP COLUMN IF EXISTS new_connections,
    DROP COLUMN IF EXISTS network;
