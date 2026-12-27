-- Rollback 0090: how each refit did on the nights since goes. Which one is in force stays: those are
-- the columns of 0086. Roll data-platform back first: its `model_trial` pipeline writes these.

ALTER TABLE nba.model_versions
    DROP COLUMN IF EXISTS trial_ended_at,
    DROP COLUMN IF EXISTS trial;
