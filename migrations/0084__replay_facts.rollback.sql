-- Rollback 0084: the old injury reports can be read again from the NBA (data-platform's
-- `injury_report_history` pipeline), but a saved morning can't: to keep them, dump the table first:
--   pg_dump --data-only --table=nba.morning_inputs

DROP TABLE IF EXISTS nba.injury_report_lines;
DROP TABLE IF EXISTS nba.injury_reports;
DROP TABLE IF EXISTS nba.morning_inputs;
