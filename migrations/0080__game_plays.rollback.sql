-- Rollback 0080: the plays go with the tables. The NBA keeps a finished game's file, so
-- data-platform's game_plays job reads this season's games again once the tables are back.

DROP TABLE IF EXISTS nba.game_plays;
DROP TABLE IF EXISTS nba.game_play_feeds;
