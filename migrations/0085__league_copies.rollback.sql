-- Takes out 0085. The copies are read again from ESPN if it comes back; the rosters kept of days that are over
-- can be read again too, for as long as ESPN serves them.

DROP TABLE IF EXISTS usr.league_copy_days;
DROP TABLE IF EXISTS usr.league_copies;
ALTER TABLE usr.leagues DROP CONSTRAINT IF EXISTS leagues_provider_sport_league_season_uq;
ALTER TABLE usr.leagues ADD CONSTRAINT leagues_provider_league_season_uq UNIQUE (provider, provider_league_id, season);
ALTER TABLE usr.leagues DROP COLUMN IF EXISTS sport;
