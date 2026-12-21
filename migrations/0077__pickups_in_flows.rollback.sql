-- Back to 0069's trigger. Pending rows the flows service timed go back on the events first, so
-- none is left without a time.
UPDATE usr.scheduled_pickups SET timed_by = 'events' WHERE status = 'pending' AND timed_by = 'restate';

CREATE OR REPLACE FUNCTION ops.scheduled_pickup_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    k jsonb := jsonb_build_object('pickups', jsonb_build_array(NEW.id));
BEGIN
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
    AFTER INSERT OR UPDATE OF status, not_before_at, next_attempt_at ON usr.scheduled_pickups
    FOR EACH ROW
    EXECUTE FUNCTION ops.scheduled_pickup_due();

ALTER TABLE usr.scheduled_pickups DROP CONSTRAINT IF EXISTS scheduled_pickups_timed_by_check;
ALTER TABLE usr.scheduled_pickups DROP COLUMN IF EXISTS timed_by;
