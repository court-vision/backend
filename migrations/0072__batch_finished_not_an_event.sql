-- Migration 0072: a finished pipeline batch is no longer an event.
--
-- 0066's trigger on nba.pipeline_batches recorded `<category>.finished` (post_game.finished,
-- pre_game.finished) for every dispatched batch that completed. That fired far more often than
-- anything happened: the post-game route looked every 15 minutes overnight, and each look that
-- re-dispatched a pipeline still waiting on its dependency (move_ledger behind the 2 AM CST gate
-- and ESPN) was a batch, so post_game.finished started the morning build and an engine rerun all
-- night (10 events on Dec 12-13, nearly all for nothing). pre_game.finished had no job.
--
-- The data platform now says what happened itself, once each, with ops.emit_event / ops.emit_due:
-- - slate.final {dates}: live stats has every game of the night final and stored; it starts the
--   night's post-game batch.
-- - post_game.due {dates}: the post-game route's next look at a night (a gate, a retry, the
--   window's close), a due event (0069).
-- - game_logs.stored {dates}: the batch that stored the night's game logs and season totals; the
--   pricing engine reruns on it.
-- - daily_rankings.due {dates}: the morning build's next try, a due event.
-- None needs a trigger, so this drops 0066's batch trigger and its function. Nothing else of 0066
-- changes.

DROP TRIGGER IF EXISTS pipeline_batches_finished ON nba.pipeline_batches;
DROP FUNCTION IF EXISTS ops.pipeline_batches_finished();
