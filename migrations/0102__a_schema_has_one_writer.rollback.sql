-- transactional: false
-- Rollback 0102: the six tables go back under their old names, and no service has a role with rights. Not for a database
-- whose services already name `league` or take a role. The roles themselves stay: they belong to the whole server.

DROP OWNED BY backend, data_platform, features;
DROP FUNCTION IF EXISTS nba.refresh_rankings(boolean);

DROP VIEW IF EXISTS usr.league_copies;
ALTER TABLE league.league_copies SET SCHEMA usr;
DROP VIEW IF EXISTS usr.league_copy_days;
ALTER TABLE league.league_copy_days SET SCHEMA usr;
DROP VIEW IF EXISTS usr.lineup_snapshots;
ALTER TABLE league.lineup_snapshots SET SCHEMA usr;
DROP VIEW IF EXISTS usr.lineup_snapshot_players;
ALTER TABLE league.lineup_snapshot_players SET SCHEMA usr;
DROP VIEW IF EXISTS usr.move_outcomes;
ALTER TABLE league.move_outcomes SET SCHEMA usr;
DROP VIEW IF EXISTS stats_s2.daily_matchup_scores;
ALTER TABLE league.daily_matchup_scores SET SCHEMA stats_s2;
DROP SCHEMA league;
