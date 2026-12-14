DROP TRIGGER IF EXISTS stream_lane_due ON usr.stream_lanes;
DROP TRIGGER IF EXISTS scheduled_pickup_due ON usr.scheduled_pickups;
DROP FUNCTION IF EXISTS ops.stream_lane_due();
DROP FUNCTION IF EXISTS ops.scheduled_pickup_due();
DROP FUNCTION IF EXISTS ops.emit_due(text, jsonb, timestamp with time zone);
DROP FUNCTION IF EXISTS ops.cancel_due(text, jsonb);
DELETE FROM ops.events WHERE due_at IS NOT NULL;
DROP INDEX IF EXISTS ops.events_due_idx;
ALTER TABLE ops.events DROP COLUMN IF EXISTS due_at;
