-- Migration 0085: one live copy of every fantasy league (the Backboard row `next-infra-project`, step 2).
--
-- Until now whoever needed a league (a desk, Dime, auto-lineup, a nightly job) asked ESPN for it again. From
-- here on the data platform alone asks, on the beat gofer's flows keep, and stores ESPN's own answer:
--
--   usr.league_copies      a row per league: the answer without its rosters, and a version that goes up
--                          whenever something in the copy has changed
--   usr.league_copy_days   every team's roster in one scoring period (a day in the NBA), as ESPN answers it.
--                          One that is over stays as it ended.
--
-- Nothing reads them yet but the check that holds the copy against a live read. What each column holds is in
-- cv-core (cv_core/db/models/league_copies.py), and cv_core/db/league_copy.py puts a period back together.
--
-- A league also says its sport now. ESPN numbers each sport's leagues on their own, so a football league and a
-- basketball league with the same number and season would have been one row.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.leagues ADD COLUMN IF NOT EXISTS sport varchar(8) NOT NULL DEFAULT 'nba';
ALTER TABLE usr.leagues DROP CONSTRAINT IF EXISTS leagues_provider_league_season_uq;
ALTER TABLE usr.leagues DROP CONSTRAINT IF EXISTS leagues_provider_sport_league_season_uq;
ALTER TABLE usr.leagues ADD CONSTRAINT leagues_provider_sport_league_season_uq
    UNIQUE (provider, sport, provider_league_id, season);

CREATE TABLE IF NOT EXISTS usr.league_copies (
    league_id          integer                  PRIMARY KEY REFERENCES usr.leagues (id) ON DELETE CASCADE,
    version            bigint                   NOT NULL,
    scoring_period_id  integer                  NOT NULL,
    answer             jsonb                    NOT NULL,
    etag               varchar(128),
    read_as_team_id    integer                  REFERENCES usr.teams (team_id) ON DELETE SET NULL,
    changed_at         timestamp with time zone NOT NULL DEFAULT now(),
    checked_at         timestamp with time zone NOT NULL DEFAULT now(),
    days_checked_at    timestamp with time zone NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS usr.league_copy_days (
    league_id          integer                  NOT NULL REFERENCES usr.leagues (id) ON DELETE CASCADE,
    scoring_period_id  integer                  NOT NULL,
    starts_on          date                     NOT NULL,
    version            bigint                   NOT NULL,
    teams              jsonb                    NOT NULL,
    etag               varchar(128),
    changed_at         timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (league_id, scoring_period_id)
);

-- Deleting a team looks for the copies read with its sign-in
CREATE INDEX IF NOT EXISTS league_copies_read_as ON usr.league_copies (read_as_team_id);
