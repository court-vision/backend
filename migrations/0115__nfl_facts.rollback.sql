-- Rollback 0115: nothing is lost for good. Applied again, data-platform's `nfl_week` and `nfl_stats` pipelines fill the
-- tables from the same public sources (`nfl_stats` with every season asked for). The three roles stay: they are 0102's.

DROP TABLE IF EXISTS nfl.week_reports;
DROP TABLE IF EXISTS nfl.player_weeks;
DROP TABLE IF EXISTS nfl.games;
DROP TABLE IF EXISTS nfl.players;
DROP SCHEMA IF EXISTS nfl;
