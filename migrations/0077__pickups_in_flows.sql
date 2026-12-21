-- Migration 0077: a pickup can be timed by the flows service on Restate instead of its due events.
--
-- Durable flows on Restate (Backboard row restate-flows), step 1: on the pilot teams a pickup is a
-- command. The backend calls the flows service's Pickup object through Restate, and the object's
-- first step writes the row (POST /v1/internal/flows/pickups/{id}/write); its next line is a timer
-- for the first attempt, held by Restate. Such a row records no due event: the object, not
-- cron-runner, says when it is tried, and the executor's own runs leave it alone.
--
-- `timed_by`: 'events' (every row until now, and every row the old image inserts during a deploy,
-- by the default) or 'restate'. Putting a pending row back on the events is one update,
--     UPDATE usr.scheduled_pickups SET timed_by = 'events' WHERE status = 'pending' AND timed_by = 'restate';
-- which records its due event (the trigger now fires on the column too).

ALTER TABLE usr.scheduled_pickups
    ADD COLUMN IF NOT EXISTS timed_by text NOT NULL DEFAULT 'events';
ALTER TABLE usr.scheduled_pickups
    DROP CONSTRAINT IF EXISTS scheduled_pickups_timed_by_check;
ALTER TABLE usr.scheduled_pickups
    ADD CONSTRAINT scheduled_pickups_timed_by_check CHECK (timed_by IN ('events', 'restate'));

-- As in 0069, plus: a row the flows service times is never due on the bus.
CREATE OR REPLACE FUNCTION ops.scheduled_pickup_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    k jsonb := jsonb_build_object('pickups', jsonb_build_array(NEW.id));
BEGIN
    IF NEW.timed_by = 'restate' THEN
        IF TG_OP = 'UPDATE' AND OLD.timed_by IS DISTINCT FROM NEW.timed_by THEN
            PERFORM ops.cancel_due('pickup.due', k);
        END IF;
        RETURN NULL;
    END IF;
    IF NEW.status = 'pending' THEN
        PERFORM ops.emit_due('pickup.due', k,
                             GREATEST(NEW.not_before_at, COALESCE(NEW.next_attempt_at, NEW.not_before_at)));
    ELSE
        PERFORM ops.cancel_due('pickup.due', k);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS scheduled_pickup_due ON usr.scheduled_pickups;
CREATE TRIGGER scheduled_pickup_due
    AFTER INSERT OR UPDATE OF status, not_before_at, next_attempt_at, timed_by ON usr.scheduled_pickups
    FOR EACH ROW
    EXECUTE FUNCTION ops.scheduled_pickup_due();
