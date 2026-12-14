-- Migration 0069: due events. A row's own time is its trigger (the trigger runner's step 4).
--
-- James (2026-12-13): no call or event that does nothing. Until now cron-runner called
-- POST /jobs/pickups/run every minute and the backend scanned usr.scheduled_pickups and
-- usr.stream_lanes for a due row; nearly every call found none, though each row already
-- holds the time it is due. Now the time on the row is the trigger: writing a pending
-- pickup or an active lane records an event with a due time (`due_at`), and cron-runner
-- calls the job at that time, naming the rows. The route runs those rows and knows
-- nothing about schedules.
--
-- An event with a due time is held until then: cron-runner sends a job only the events
-- whose `due_at` has passed (by the database's clock), and sleeps until the next one. A
-- row holds one such event at a time: each write replaces the one not yet handled
-- (ops.emit_due), so a pickup that is claimed (its lease), deferred (its retry time) or
-- rescheduled is due once, at its newest time, and one that settles or is cancelled is
-- not due at all (ops.cancel_due). A claim's lease is a due time too: an attempt that
-- dies with its process is tried again when the lease ends, as the minute tick did.
--
-- Kinds (keys are arrays, as on every event):
-- - pickup.due {pickups}: a pending usr.scheduled_pickups row, due at the later of its
--   first attempt (not_before_at) and its retry or lease (next_attempt_at).
-- - lane.due {lanes}: an active usr.stream_lanes row with a next decision (next_decision_at,
--   which is also its lease while a decision runs).
--
-- The rows pending or active now get their events here, so none is lost when the minute
-- tick stops.

ALTER TABLE ops.events ADD COLUMN IF NOT EXISTS due_at timestamp with time zone;

CREATE INDEX IF NOT EXISTS events_due_idx ON ops.events (kind, due_at) WHERE due_at IS NOT NULL;

-- Forget a row's due event that no job has handled yet (its time moved, or it is no
-- longer due). A handled one stays, as the record of a run.
CREATE OR REPLACE FUNCTION ops.cancel_due(p_kind text, p_keys jsonb)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    n integer;
BEGIN
    DELETE FROM ops.events e
    WHERE e.kind = p_kind
      AND e.keys = p_keys
      AND e.due_at IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id);
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END;
$$;

-- A row's due event: replaces the one not yet handled, records the new time and notifies
-- (cron-runner sets its timer from the table, so a notify for a later time costs it one read).
CREATE OR REPLACE FUNCTION ops.emit_due(p_kind text, p_keys jsonb, p_due_at timestamp with time zone)
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    new_id bigint;
BEGIN
    PERFORM ops.cancel_due(p_kind, p_keys);
    INSERT INTO ops.events (kind, keys, due_at)
    VALUES (p_kind, COALESCE(p_keys, '{}'::jsonb), p_due_at)
    RETURNING id INTO new_id;
    PERFORM pg_notify('cv_events', json_build_object('id', new_id, 'kind', p_kind)::text);
    RETURN new_id;
END;
$$;

-- usr.scheduled_pickups: a pending row is due at the later of its first attempt and its
-- retry (or the lease of the attempt running now); any other status is not due. Row by
-- row: each row has its own time. A write that names one of the three columns re-records
-- the event even with the same values, which is how a run puts back a row it was sent
-- before the row was due.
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

-- usr.stream_lanes: an active lane with a next decision is due then (the time is also the
-- lease while a decision runs); a paused or ended lane, or one with no next decision, is not.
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

-- What is pending or active now.
SELECT count(ops.emit_due('pickup.due', jsonb_build_object('pickups', jsonb_build_array(id)),
                          GREATEST(not_before_at, COALESCE(next_attempt_at, not_before_at))))
FROM usr.scheduled_pickups
WHERE status = 'pending';

SELECT count(ops.emit_due('lane.due', jsonb_build_object('lanes', jsonb_build_array(id)), next_decision_at))
FROM usr.stream_lanes
WHERE status = 'active' AND next_decision_at IS NOT NULL;
