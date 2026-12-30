-- transactional: false
-- Rollback 0102: the six tables go back under their old names, and no service has a role with rights. Not for a database
-- whose services already name `league` or take a role. The roles themselves stay: they belong to the whole server.
--
-- yoyo also undoes a start that failed half way with these, counted from the end: the last eight mirror the migration's first
-- eight, one for one. So each asks whether there is anything to undo.

DO $$
DECLARE service text;
BEGIN
    FOREACH service IN ARRAY ARRAY['backend', 'data_platform', 'features'] LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = service) THEN
            EXECUTE format('DROP OWNED BY %I', service);
        END IF;
    END LOOP;
END $$;
DROP FUNCTION IF EXISTS nba.refresh_rankings(boolean);

DO $$
BEGIN
    IF to_regclass('league.daily_matchup_scores') IS NOT NULL THEN
        DROP VIEW stats_s2.daily_matchup_scores;
        ALTER TABLE league.daily_matchup_scores SET SCHEMA stats_s2;
    END IF;
END $$;
DO $$
BEGIN
    IF to_regclass('league.move_outcomes') IS NOT NULL THEN
        DROP VIEW usr.move_outcomes;
        ALTER TABLE league.move_outcomes SET SCHEMA usr;
    END IF;
END $$;
DO $$
BEGIN
    IF to_regclass('league.lineup_snapshot_players') IS NOT NULL THEN
        DROP VIEW usr.lineup_snapshot_players;
        ALTER TABLE league.lineup_snapshot_players SET SCHEMA usr;
    END IF;
END $$;
DO $$
BEGIN
    IF to_regclass('league.lineup_snapshots') IS NOT NULL THEN
        DROP VIEW usr.lineup_snapshots;
        ALTER TABLE league.lineup_snapshots SET SCHEMA usr;
    END IF;
END $$;
DO $$
BEGIN
    IF to_regclass('league.league_copy_days') IS NOT NULL THEN
        DROP VIEW usr.league_copy_days;
        ALTER TABLE league.league_copy_days SET SCHEMA usr;
    END IF;
END $$;
DO $$
BEGIN
    IF to_regclass('league.league_copies') IS NOT NULL THEN
        DROP VIEW usr.league_copies;
        ALTER TABLE league.league_copies SET SCHEMA usr;
    END IF;
END $$;

DROP FUNCTION IF EXISTS pg_temp.to_league(text, text);
DROP SCHEMA IF EXISTS league;
