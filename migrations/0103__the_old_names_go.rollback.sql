-- transactional: false
-- Rollback 0103: the old names again, for the builds from before 0102, each with the rights it had.
--
-- yoyo also undoes a start that failed half way with these, counted from the end: they mirror the migration's six, one for one.

DO $$
DECLARE login text;
BEGIN
    CREATE OR REPLACE VIEW stats_s2.daily_matchup_scores AS SELECT * FROM league.daily_matchup_scores;
    GRANT SELECT ON stats_s2.daily_matchup_scores TO backend;
    GRANT SELECT, INSERT, UPDATE, DELETE ON stats_s2.daily_matchup_scores TO data_platform;
    -- The Developer desk's query tool gets each new view here without being asked, and never reads `league` (0102)
    FOREACH login IN ARRAY ARRAY['sqlmate_query', 'sqlmate_app'] LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = login) THEN
            EXECUTE format('REVOKE ALL ON stats_s2.daily_matchup_scores FROM %I', login);
        END IF;
    END LOOP;
END $$;
DO $$
BEGIN
    CREATE OR REPLACE VIEW usr.move_outcomes AS SELECT * FROM league.move_outcomes;
    GRANT INSERT, UPDATE, DELETE ON usr.move_outcomes TO data_platform;
    REVOKE INSERT, UPDATE, DELETE ON usr.move_outcomes FROM backend;
END $$;
DO $$
BEGIN
    CREATE OR REPLACE VIEW usr.lineup_snapshot_players AS SELECT * FROM league.lineup_snapshot_players;
    GRANT INSERT, UPDATE, DELETE ON usr.lineup_snapshot_players TO data_platform;
    REVOKE INSERT, UPDATE, DELETE ON usr.lineup_snapshot_players FROM backend;
END $$;
DO $$
BEGIN
    CREATE OR REPLACE VIEW usr.lineup_snapshots AS SELECT * FROM league.lineup_snapshots;
    GRANT INSERT, UPDATE, DELETE ON usr.lineup_snapshots TO data_platform;
    REVOKE INSERT, UPDATE, DELETE ON usr.lineup_snapshots FROM backend;
END $$;
DO $$
BEGIN
    CREATE OR REPLACE VIEW usr.league_copy_days AS SELECT * FROM league.league_copy_days;
    GRANT INSERT, UPDATE, DELETE ON usr.league_copy_days TO data_platform;
    REVOKE INSERT, UPDATE, DELETE ON usr.league_copy_days FROM backend;
END $$;
DO $$
BEGIN
    CREATE OR REPLACE VIEW usr.league_copies AS SELECT * FROM league.league_copies;
    GRANT INSERT, UPDATE, DELETE ON usr.league_copies TO data_platform;
    REVOKE INSERT, UPDATE, DELETE ON usr.league_copies FROM backend;
END $$;
