-- transactional: false
-- Migration 0103: the views under the old names of the tables that 0102 moved to `league` go. Both services name `league`
-- itself since, so nothing asks for them. They hold nothing of their own, and the rollback makes them again.
--
-- One at a time, each committed by itself (the first line), and safe to run again. The rollback file mirrors them, one for one
-- (README.md says why).

DROP VIEW IF EXISTS usr.league_copies;
DROP VIEW IF EXISTS usr.league_copy_days;
DROP VIEW IF EXISTS usr.lineup_snapshots;
DROP VIEW IF EXISTS usr.lineup_snapshot_players;
DROP VIEW IF EXISTS usr.move_outcomes;
DROP VIEW IF EXISTS stats_s2.daily_matchup_scores;
