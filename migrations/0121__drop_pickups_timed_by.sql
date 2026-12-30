-- Migration 0121: a scheduled pickup lets go of `timed_by` (0077), the last piece of the event bus (the Backboard
-- row `restate-flows`).
--
-- It said which of two roads timed a pickup, the bus or the flows, while both ran. The bus went with 0095 on
-- 2026-12-29, every row says 'restate' since 0081, and no service has read or written it since then. Its CHECK goes with it.

ALTER TABLE usr.scheduled_pickups DROP COLUMN IF EXISTS timed_by;
