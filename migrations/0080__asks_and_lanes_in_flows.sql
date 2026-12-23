-- Migration 0080: every pickup, stream lane and ask is timed by the flows service on Restate.
--
-- Durable flows on Restate (Backboard row restate-flows), step 3. Step 1 put the pilot teams' pickups
-- in flows (migration 0077); now every team's are, with the stream lanes and what a user asks Dime to
-- do at a time. Each is a command to an object in the flows service, which holds the timer, so the
-- rows' due events (pickup.due and lane.due, migration 0069; ask.due, 0070) have no reader any more:
-- their triggers go, and the events no job has handled with them.
--
-- The rows waiting now need nothing here. When it starts, the flows service asks the backend for every
-- timer the rows call for (POST /v1/internal/flows/timers) and sets the ones it doesn't hold.
--
-- Dime's scheduled check-ins stay on the bus (checkin.due, checkin.stale) until step 5, so a team
-- that a check-in leaves still puts its waiting check-in back. Its waiting asks are told by the
-- backend itself (services/ask_flow.py `freed`).
--
-- `timed_by` (0077) says 'restate' on every row from here on. The column is dropped with the bus.

DROP TRIGGER IF EXISTS scheduled_pickup_due ON usr.scheduled_pickups;
DROP TRIGGER IF EXISTS stream_lane_due ON usr.stream_lanes;
DROP TRIGGER IF EXISTS ai_ask_due ON usr.ai_asks;
DROP FUNCTION IF EXISTS ops.scheduled_pickup_due();
DROP FUNCTION IF EXISTS ops.stream_lane_due();
DROP FUNCTION IF EXISTS ops.ai_ask_due();

DELETE FROM ops.events e
WHERE e.kind IN ('pickup.due', 'lane.due', 'ask.due')
  AND NOT EXISTS (SELECT 1 FROM ops.events_handled h WHERE h.event_id = e.id);

ALTER TABLE usr.scheduled_pickups ALTER COLUMN timed_by SET DEFAULT 'restate';
UPDATE usr.scheduled_pickups SET timed_by = 'restate' WHERE status = 'pending' AND timed_by <> 'restate';

-- As in 0070, without the asks.
CREATE OR REPLACE FUNCTION ops.ai_team_freed(p_team_id integer, p_stale_at timestamp with time zone)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF p_stale_at IS NOT NULL THEN
        UPDATE usr.autopilot SET next_checkin_at = now()
        WHERE team_id = p_team_id AND paused_at IS NULL AND next_checkin_at = p_stale_at;
    END IF;
END;
$$;
