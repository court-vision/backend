-- Rollback 0063: drop the note. Nothing else is needed for every line to be
-- the game log's again: without the note, the data platform's next nightly
-- comparison with the log sees those lines differ from it and rewrites them
-- whole, fantasy points included.
ALTER TABLE nba.player_game_stats DROP COLUMN IF EXISTS game_log_says;
