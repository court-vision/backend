-- Takes out 0083. A late scratch answered since is forgotten: the code before it keeps its own ledger
-- (ops.event_answers), so an event sent again across the rollback may be answered twice. The data platform
-- writes the two columns: take its deploy back first.

DROP FUNCTION IF EXISTS usr.dime_teams_of_news(bigint[]);
DROP FUNCTION IF EXISTS usr.dime_teams_of_players(integer[]);
DROP TABLE IF EXISTS usr.settings_saves;
DROP TABLE IF EXISTS usr.late_scratch_teams;
DROP TABLE IF EXISTS usr.late_scratches;
DROP INDEX IF EXISTS nba.player_availability_news_at;
DROP INDEX IF EXISTS nba.player_availability_moved_at;
ALTER TABLE nba.player_availability DROP COLUMN IF EXISTS news_at;
ALTER TABLE nba.player_availability DROP COLUMN IF EXISTS moved_at;
