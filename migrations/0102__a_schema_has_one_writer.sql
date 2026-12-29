-- transactional: false
-- Migration 0102: the schema's name says who writes it, and Postgres refuses the rest (the Backboard row `boundary-checks`).
--
--   nba      the NBA's facts, and what we make of them          the data platform writes
--   league   facts about fantasy leagues (new)                  the data platform writes
--   usr      people, their teams, and what was done for them    the backend writes
--   ops      what we measure                                    moxie writes, with a login of its own (0089)
--
-- 1. Six tables move to `league`: our copies of the leagues, each night's lineups, what a team's moves earned and the
--    matchups' scores by day. The data platform wrote them, and they stood in `usr` and `stats_s2`. Under each old name
--    stays a view that reads and writes the table, for the builds that still use it. The views go in a later migration.
--    Until then a new column on one of the six needs its view made again (README.md says how).
-- 2. A role for each service, that nobody can sign in with. A service signs in as it always has and takes its role as its
--    connection opens (`-c role=backend`, cv_core/service_role.py). So there is no new password, and every database that
--    these migrations make has the roles. Nobody asks for a role yet: until a service does, nothing changes for it.
-- 3. What a table made later allows, so that a new one needs no thought.
--
-- One statement at a time, each committed by itself (the first line), so that no lock is held while the next is waited for.
-- A move takes its lock for a moment: nothing in the table is touched. One that can't get it in 5 s fails the startup, and yoyo
-- undoes the statements before it, each with its pair in the rollback file, counted from that file's end. So its last eight
-- mirror the first eight here, one for one. The next start begins again. Every statement is safe to run twice, for a start that
-- is killed before it could undo anything.
--
-- A database restored from a dump has no roles, because a dump leaves them out, and it says that this has run. Make the
-- three by hand first (the first statement under 2), then restore.

-- ---- 1. the league's facts ----------------------------------------------------------------------------------------------

CREATE SCHEMA IF NOT EXISTS league;

CREATE OR REPLACE FUNCTION pg_temp.to_league(old text, name text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF to_regclass(format('league.%I', name)) IS NULL THEN
        EXECUTE format('ALTER TABLE %I.%I SET SCHEMA league', old, name);
        EXECUTE format('CREATE VIEW %I.%I AS SELECT * FROM league.%I', old, name, name);
        EXECUTE format('COMMENT ON VIEW %I.%I IS %L', old, name,
                       format('The old name of league.%s (0102), for a build that still uses it.', name));
    END IF;
END $$;

SELECT pg_temp.to_league('usr', 'league_copies');
SELECT pg_temp.to_league('usr', 'league_copy_days');
SELECT pg_temp.to_league('usr', 'lineup_snapshots');
SELECT pg_temp.to_league('usr', 'lineup_snapshot_players');
SELECT pg_temp.to_league('usr', 'move_outcomes');
SELECT pg_temp.to_league('stats_s2', 'daily_matchup_scores');

COMMENT ON SCHEMA nba IS 'The NBA''s facts, and what we make of them. The data platform writes it.';
COMMENT ON SCHEMA league IS 'Facts about fantasy leagues, as ESPN and Yahoo say them. The data platform writes it.';
COMMENT ON SCHEMA usr IS 'People, their teams, and what was done for them. The backend writes it.';
COMMENT ON SCHEMA ops IS 'What we measure. moxie writes it.';

-- The Developer desk's query tool is for the NBA's facts. Its two logins read `nba` and `stats_s2`, never `league`, and get
-- each new table there without being asked: the view too.
DO $$
DECLARE login text;
BEGIN
    FOREACH login IN ARRAY ARRAY['sqlmate_query', 'sqlmate_app'] LOOP
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = login) THEN
            EXECUTE format('REVOKE ALL ON stats_s2.daily_matchup_scores FROM %I', login);
        END IF;
    END LOOP;
END $$;

-- ---- 2. the roles, and what each may do ---------------------------------------------------------------------------------

DO $$
DECLARE service text;
BEGIN
    FOREACH service IN ARRAY ARRAY['backend', 'data_platform', 'features'] LOOP
        BEGIN
            EXECUTE format('CREATE ROLE %I NOLOGIN', service);
        EXCEPTION WHEN duplicate_object OR unique_violation THEN
            NULL;       -- a role belongs to the whole server, and another database on it was here first
        END;
        IF NOT pg_has_role(current_user, service, 'MEMBER') THEN
            EXECUTE format('GRANT %I TO CURRENT_USER', service);
        END IF;
    END LOOP;
END $$;

-- The backend and the data platform read each other's tables. That is what sharing a database is for.
GRANT USAGE ON SCHEMA nba, league, usr, ops, stats_s2 TO backend, data_platform;
GRANT SELECT ON ALL TABLES IN SCHEMA nba, league, usr, ops, stats_s2 TO backend, data_platform;

GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA nba, league TO data_platform;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA nba, league TO data_platform;
GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA usr TO backend;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA usr TO backend;

-- features prices players: it reads the NBA's facts, never sees a user, and writes nothing.
GRANT USAGE ON SCHEMA nba TO features;
GRANT SELECT ON ALL TABLES IN SCHEMA nba TO features;

-- The old names, as long as they are here.
GRANT INSERT, UPDATE, DELETE ON usr.league_copies, usr.league_copy_days, usr.lineup_snapshots, usr.lineup_snapshot_players,
    usr.move_outcomes, stats_s2.daily_matchup_scores TO data_platform;
REVOKE INSERT, UPDATE, DELETE ON usr.league_copies, usr.league_copy_days, usr.lineup_snapshots, usr.lineup_snapshot_players,
    usr.move_outcomes FROM backend;

-- What crosses the line today. Each goes with the work that ends it.
--   The data platform sends the alerts before a game and notes them, until the backend does both (the Backboard row
--   `teams-leave-data-platform`).
GRANT INSERT, UPDATE ON usr.notification_log TO data_platform;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA usr TO data_platform;
--   A Yahoo sign-in lasts an hour, and whoever finds it over renews it (cv_core/db/credentials.py). A team whose sign-in
--   isn't in the encrypted store yet keeps it in league_info.
GRANT UPDATE (secret_ciphertext, key_version, expires_at, updated_at) ON usr.provider_connections TO data_platform;
GRANT UPDATE (league_info) ON usr.teams TO data_platform;
--   The backend's three old timing tables, until migration 0098 drops them (`metrics-system`).
DO $$
DECLARE name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['request_timings', 'browser_timings', 'optimizer_shadows'] LOOP
        IF to_regclass(format('ops.%I', name)) IS NOT NULL THEN
            EXECUTE format('GRANT INSERT, UPDATE, DELETE ON ops.%I TO backend', name);
        END IF;
    END LOOP;
END $$;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO backend;

-- Only its owner may refresh a materialized view, so the data platform asks for it here. `together` keeps the readers going
-- while it works, and needs a view that has been filled before.
CREATE OR REPLACE FUNCTION nba.refresh_rankings(together boolean) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF together THEN
        REFRESH MATERIALIZED VIEW CONCURRENTLY nba.rankings;
    ELSE
        REFRESH MATERIALIZED VIEW nba.rankings;
    END IF;
END $$;
REVOKE ALL ON FUNCTION nba.refresh_rankings(boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION nba.refresh_rankings(boolean) TO data_platform;

-- ---- 3. a table made later ----------------------------------------------------------------------------------------------

ALTER DEFAULT PRIVILEGES IN SCHEMA nba, league, usr, ops GRANT SELECT ON TABLES TO backend, data_platform;
ALTER DEFAULT PRIVILEGES IN SCHEMA nba GRANT SELECT ON TABLES TO features;
ALTER DEFAULT PRIVILEGES IN SCHEMA nba, league GRANT INSERT, UPDATE, DELETE ON TABLES TO data_platform;
ALTER DEFAULT PRIVILEGES IN SCHEMA nba, league GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO data_platform;
ALTER DEFAULT PRIVILEGES IN SCHEMA usr GRANT INSERT, UPDATE, DELETE ON TABLES TO backend;
ALTER DEFAULT PRIVILEGES IN SCHEMA usr GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO backend;
