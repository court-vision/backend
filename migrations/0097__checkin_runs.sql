-- Migration 0097: usr.ai_checkins.runs, how many times a check-in has been begun (Backboard row
-- `deploy-any-hour`).
--
-- A check-in is now a step of a durable flow, so one that was cut off (its process died) is run again. The
-- count says that this one is the second, which is told what the first had done, and stops a check-in that
-- takes its process down with it from being run for ever.
--
-- 0 once it is claimed, 1 while it first runs. Null on the check-ins from before, which no flow runs: with
-- the column in and a build from before it still serving, that build's own are told apart by it.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.ai_checkins ADD COLUMN IF NOT EXISTS runs smallint;
