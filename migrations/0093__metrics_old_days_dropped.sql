-- Migration 0093: how the metrics proxy lets go of old points (the Backboard row "Our own metrics system", step 2).
--
-- A point is kept for 30 days and its daily total for good. The points are in a table for each day, so cleaning up is
-- dropping tables. The proxy's role (metrics_writer) owns none of them and can delete nothing, so this function drops them
-- with the owner's rights, and it refuses to touch the last 30 days whoever asks.

CREATE OR REPLACE FUNCTION ops.metric_points_drop(before date) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
SET lock_timeout = '5s'
AS $$
DECLARE
    old     text;
    dropped integer := 0;
BEGIN
    -- A point's day is the day in UTC, whatever zone the caller's session is in
    IF before IS NULL OR before > (now() AT TIME ZONE 'UTC')::date - 30 THEN
        RAISE EXCEPTION 'the points of the last 30 days are kept, and % is one of them', before;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('ops.metric_points_day', 0));
    FOR old IN
        SELECT c.relname
        FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'ops.metric_points'::regclass
          AND c.relname ~ '^metric_points_[0-9]{8}$'
          AND to_date(right(c.relname, 8), 'YYYYMMDD') < before
        ORDER BY c.relname
    LOOP
        EXECUTE format('DROP TABLE ops.%I', old);
        dropped := dropped + 1;
    END LOOP;
    RETURN dropped;
END
$$;

REVOKE ALL ON FUNCTION ops.metric_points_drop(date) FROM PUBLIC;

-- ops/roles.sql makes the role, and repeats this for a database that was migrated first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'metrics_writer') THEN
        GRANT EXECUTE ON FUNCTION ops.metric_points_drop(date) TO metrics_writer;
    END IF;
END
$$;
