-- Database roles the backend needs beyond its own connection.
--
-- Run once per database (production, staging) as a superuser, in psql: the
-- \password line prompts for the password and never writes it anywhere, which
-- is why this is a psql script rather than a migration (see
-- docs/PENDING_PROD_CHECKS.md on why a role script must not ship a literal
-- password). The grants on the views are repeated by migration 0036 and by
-- any later migration that recreates them, so a database migrated before the
-- role existed catches up the next time those run; the ones below cover a
-- database migrated first.
--
--   psql "$DATABASE_URL" -f ops/roles.sql
--
-- Then set ASK_READER_DATABASE_URL on the api and api-staging services to
-- postgresql://ask_reader:<password>@<host>:<port>/<database>. The backend
-- reads only the role and password from it and connects at DATABASE_URL's
-- address, so a moved database needs no change here. Unset, the backend runs query_stats on its
-- main pool inside a read-only transaction with the same 2 s timeout, and
-- logs that it is doing so.
--
-- ask_reader: what the AI agent's query_stats tool runs as (services/ai/stats/
-- reader.py; docs/QUERY_STATS_PLAN.md). The server writes every statement it
-- runs, so this role is defence in depth: a compiler bug must still be unable
-- to read usr.* or to hold a connection for 30 s.
--   - read-only by default and a 2 s statement timeout, at the role level so
--     a connection that forgot to set them gets them anyway;
--   - USAGE on schema nba and SELECT on the two nba.ask_* views only. Views
--     run with their owner's privileges, so the role reads the tables under
--     them through the views and nowhere else;
--   - a connection limit a little above the backend's reader pool (4 per
--     process) so a leak shows up as a refused connection, not a drained
--     database.

CREATE ROLE ask_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION
    CONNECTION LIMIT 12;
\password ask_reader

ALTER ROLE ask_reader SET default_transaction_read_only = on;
ALTER ROLE ask_reader SET statement_timeout = '2s';
ALTER ROLE ask_reader SET idle_in_transaction_session_timeout = '5s';

GRANT USAGE ON SCHEMA nba TO ask_reader;
GRANT SELECT ON nba.ask_player_games, nba.ask_player_seasons TO ask_reader;

-- What the role can see, for the log. Expect exactly the two views.
SELECT table_schema, table_name, privilege_type
FROM information_schema.table_privileges
WHERE grantee = 'ask_reader'
ORDER BY 1, 2;

-- metrics_writer: what the metrics proxy connects as (the repo moxie, the only service that writes the metrics tables;
-- migration 0089). Run this part by itself where ask_reader is already there. The migration grants the same when it finds
-- the role, so either may come first.
--   - it reads and writes the four metrics tables, and no other table in the database;
--   - like every role, it can call the event bus's own functions (ops.emit_event and four more, on purpose since
--     migration 0067). They go when the bus does, with the last step of the Restate move;
--   - it can add points and never change or delete one. The table for a new day is made by a function that runs as the
--     owner, so it needs no right to create anything. Another (migration 0093) drops the days that are more than 30 days
--     ago, and refuses any other. A third (migration 0103) reads the three files that say how much memory and processor the
--     database's container takes. It takes no argument, so it reads nothing else;
--   - during a deploy two builds of the proxy run for a moment, with a pool of 4 each.
--
-- Its DATABASE_URL on the proxy is postgresql://metrics_writer:<password>@<host>:<port>/<database>, over private networking.

CREATE ROLE metrics_writer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION
    CONNECTION LIMIT 10;
\password metrics_writer

ALTER ROLE metrics_writer SET statement_timeout = '15s';
ALTER ROLE metrics_writer SET idle_in_transaction_session_timeout = '15s';

GRANT USAGE ON SCHEMA ops TO metrics_writer;
GRANT SELECT, INSERT, UPDATE ON ops.metrics, ops.metric_days, ops.alerts TO metrics_writer;
GRANT SELECT, INSERT ON ops.metric_points TO metrics_writer;
GRANT EXECUTE ON FUNCTION ops.metric_points_day(date) TO metrics_writer;
-- By itself, because it fails on a database that doesn't have migration 0093 yet. That one grants it when it runs.
GRANT EXECUTE ON FUNCTION ops.metric_points_drop(date) TO metrics_writer;
-- The same for migration 0103.
GRANT EXECUTE ON FUNCTION ops.hardware_files() TO metrics_writer;

-- Expect the four tables, and no DELETE.
SELECT table_schema, table_name, string_agg(privilege_type, ', ' ORDER BY privilege_type)
FROM information_schema.table_privileges
WHERE grantee = 'metrics_writer'
GROUP BY 1, 2
ORDER BY 1, 2;
