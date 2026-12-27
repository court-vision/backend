-- Migration 0090: a refit's trial on new games (the Backboard row "Pricing model that tests and
-- tunes itself", step 5). James, 2026-12-25: a refit that passes goes live without him.
--
-- A refit that passes on past seasons (`passes`) is tried on the nights since it was made, beside
-- the version in force, before it prices anything. data-platform's `model_trial` pipeline has the
-- engine score both on every night that is over (POST /v1/refit/trial), a night at a time:
--
--   trial           the engine's newest answer: {nights: ["2026-12-26", ...], lines, board, outcome},
--                   `outcome` being running, held or harmed. NULL: no night yet.
--   trial_ended_at  when it held or did harm. One that held is adopted in the same transaction, with
--                   `adopted_by` 'trial'. One that did harm is never tried again. Set too when other
--                   numbers were put in force by hand meanwhile: its trial is over.
--
-- So a version still to be tried passes, was never adopted, and has no `trial_ended_at`. Adopting one
-- by hand on the Refits page ends the wait and leaves these two as they are.

SET LOCAL lock_timeout = '5s';

ALTER TABLE nba.model_versions
    ADD COLUMN IF NOT EXISTS trial          jsonb,
    ADD COLUMN IF NOT EXISTS trial_ended_at timestamp with time zone;
