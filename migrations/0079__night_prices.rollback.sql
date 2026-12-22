-- Rollback 0079: every price kept goes with the table, and the engine can't say
-- again what it said then. To keep them, dump the table first:
--   pg_dump --data-only --table=nba.night_prices

DROP TABLE IF EXISTS nba.night_prices;
