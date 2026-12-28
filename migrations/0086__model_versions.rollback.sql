-- Rollback 0086: every stored refit goes with the table, and when each was adopted. The engine prices
-- on its own file again from its next build. The model can be refitted, but not under the old numbers,
-- which stored rows name (`raw.version`: `...+fit-<id>`): to keep them, dump the table first:
--   pg_dump --data-only --table=nba.model_versions
-- To go back from a refit, press Go back on the dashboard's Refits page instead.

DROP TABLE IF EXISTS nba.model_versions;
