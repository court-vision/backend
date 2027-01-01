-- The tables and what was in them don't come back. The rollbacks of 0102 and 0103 name the schema.
CREATE SCHEMA IF NOT EXISTS stats_s2;

GRANT USAGE ON SCHEMA stats_s2 TO backend, data_platform;
