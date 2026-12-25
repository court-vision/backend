-- Rollback 0088: the Model page has nothing to draw until the table is back. Nothing is lost for good: with
-- the migration applied again, the next morning's `model_score` run fills the season in.

ALTER TABLE nba.model_scores DROP COLUMN IF EXISTS steps;
DROP TABLE IF EXISTS nba.night_lines;
