-- Rollback 0103: the old names again, for the builds from before 0102.

CREATE OR REPLACE VIEW usr.league_copies AS SELECT * FROM league.league_copies;
CREATE OR REPLACE VIEW usr.league_copy_days AS SELECT * FROM league.league_copy_days;
CREATE OR REPLACE VIEW usr.lineup_snapshots AS SELECT * FROM league.lineup_snapshots;
CREATE OR REPLACE VIEW usr.lineup_snapshot_players AS SELECT * FROM league.lineup_snapshot_players;
CREATE OR REPLACE VIEW usr.move_outcomes AS SELECT * FROM league.move_outcomes;
CREATE OR REPLACE VIEW stats_s2.daily_matchup_scores AS SELECT * FROM league.daily_matchup_scores;

GRANT SELECT, INSERT, UPDATE, DELETE ON usr.league_copies, usr.league_copy_days, usr.lineup_snapshots,
    usr.lineup_snapshot_players, usr.move_outcomes, stats_s2.daily_matchup_scores TO data_platform;
REVOKE INSERT, UPDATE, DELETE ON usr.league_copies, usr.league_copy_days, usr.lineup_snapshots, usr.lineup_snapshot_players,
    usr.move_outcomes FROM backend;
