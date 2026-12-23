-- Back to the triggers of 0077 (pickups), 0069 (lanes) and 0070 (asks), and each row that is waiting
-- back on the bus, so none is left without a time: the pickups by their column, the lanes and asks by
-- writing their time to itself.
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

CREATE OR REPLACE FUNCTION ops.stream_lane_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    k jsonb := jsonb_build_object('lanes', jsonb_build_array(NEW.id));
BEGIN
    IF NEW.status = 'active' AND NEW.next_decision_at IS NOT NULL THEN
        PERFORM ops.emit_due('lane.due', k, NEW.next_decision_at);
    ELSE
        PERFORM ops.cancel_due('lane.due', k);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS stream_lane_due ON usr.stream_lanes;
CREATE TRIGGER stream_lane_due
    AFTER INSERT OR UPDATE OF status, next_decision_at ON usr.stream_lanes
    FOR EACH ROW
    EXECUTE FUNCTION ops.stream_lane_due();

CREATE OR REPLACE FUNCTION ops.ai_ask_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    k jsonb := jsonb_build_object('asks', jsonb_build_array(NEW.id));
BEGIN
    IF NEW.state = 'pending' THEN
        PERFORM ops.emit_due('ask.due', k, NEW.due_at);
    ELSE
        PERFORM ops.cancel_due('ask.due', k);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS ai_ask_due ON usr.ai_asks;
CREATE TRIGGER ai_ask_due
    AFTER INSERT OR UPDATE OF state, due_at ON usr.ai_asks
    FOR EACH ROW
    EXECUTE FUNCTION ops.ai_ask_due();

CREATE OR REPLACE FUNCTION ops.ai_team_freed(p_team_id integer, p_stale_at timestamp with time zone)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE usr.ai_asks SET due_at = due_at
    WHERE team_id = p_team_id AND state = 'pending' AND due_at <= now();
    IF p_stale_at IS NOT NULL THEN
        UPDATE usr.autopilot SET next_checkin_at = now()
        WHERE team_id = p_team_id AND paused_at IS NULL AND next_checkin_at = p_stale_at;
    END IF;
END;
$$;

ALTER TABLE usr.scheduled_pickups ALTER COLUMN timed_by SET DEFAULT 'events';
UPDATE usr.scheduled_pickups SET timed_by = 'events' WHERE status = 'pending' AND timed_by = 'restate';
UPDATE usr.stream_lanes SET next_decision_at = next_decision_at
WHERE status = 'active' AND next_decision_at IS NOT NULL;
UPDATE usr.ai_asks SET due_at = due_at WHERE state = 'pending';
