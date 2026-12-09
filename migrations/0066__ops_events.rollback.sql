DROP TRIGGER IF EXISTS pipeline_batches_finished ON nba.pipeline_batches;
DROP FUNCTION IF EXISTS ops.pipeline_batches_finished();
DROP FUNCTION IF EXISTS ops.emit_event(text, jsonb);
DROP TABLE IF EXISTS ops.events_handled;
DROP TABLE IF EXISTS ops.events;
