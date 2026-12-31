-- Rollback 0125: what a season's players did can be read from ESPN again (data-platform's `mlb_facts` pipeline, with the
-- season asked for). Two tables can't: `starters` and `projections` hold what ESPN said on each day, and it keeps no old word.

DROP TABLE IF EXISTS mlb.projections;
DROP TABLE IF EXISTS mlb.player_games;
DROP TABLE IF EXISTS mlb.starters;
DROP TABLE IF EXISTS mlb.games;
DROP TABLE IF EXISTS mlb.players;
DROP SCHEMA IF EXISTS mlb;
