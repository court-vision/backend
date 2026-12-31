-- Migration 0125: the schema `mlb`, baseball's facts (the Backboard row `baseball`).
--
-- As `nba` and `nfl` are for their sports, and nothing about a user or a league. data-platform writes these five tables, all
-- of them from ESPN's fantasy API. The baseball model in features reads them, and so does the backend.
--
-- A player is ESPN's id, and one who hits and pitches is one player. A team is ESPN's code. What happened is kept by game and
-- never by day, because a team can play twice in one: `day` is the lineup day, ESPN's scoring period by its date. A stat line
-- is {stat: count} by the keys of cv-core's `cv_core/sports/mlb.py`, without the rates, and a stat that isn't in it is zero.
-- Only the regular season is here.
--
-- No foreign keys: a line, a starter or a projection can come before its player or its game does.
-- A season is about 2,460 games, 71,000 lines, 15,000 words on starters and up to 300,000 projections, some 130 MB.

SET LOCAL lock_timeout = '5s';

CREATE SCHEMA IF NOT EXISTS mlb;

CREATE TABLE IF NOT EXISTS mlb.players (
    id                bigint                      PRIMARY KEY,
    name              text                        NOT NULL,
    name_normalized   text                        NOT NULL,   -- cv_core's normalize_name
    position          varchar(8)                  NOT NULL,   -- his first: SP, RP, C, 1B, 2B, 3B, SS, LF, CF, RF, DH
    eligible_slots    smallint[]                  NOT NULL DEFAULT '{}',      -- ESPN's slot ids, by its own default rules
    team              varchar(8),                             -- today's; null: on no team
    injury_status     varchar(32),                            -- today's, in ESPN's word: ACTIVE, DAY_TO_DAY, OUT, ...
    updated_at        timestamp with time zone    NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS players_name_normalized ON mlb.players (name_normalized);

CREATE TABLE IF NOT EXISTS mlb.games (
    id                bigint                      PRIMARY KEY,    -- ESPN's event id
    season            smallint                    NOT NULL,       -- its year
    scoring_period    smallint                    NOT NULL,       -- ESPN's: opening night's day is 1
    day               date                        NOT NULL,       -- the same as a date
    starts_at         timestamp with time zone,                   -- null: the hour isn't set
    home_team         varchar(8)                  NOT NULL,
    away_team         varchar(8)                  NOT NULL,
    status            smallint                    NOT NULL DEFAULT 1,     -- 0 not played on its day, 1 to come, 2 on, 3 final
    updated_at        timestamp with time zone    NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS games_day ON mlb.games (day);

-- What ESPN has said of who starts a game, each time it said something new. The newest row of a player and a game is what
-- stands, and the ones before it say how early ESPN was right.
CREATE TABLE IF NOT EXISTS mlb.starters (
    game_id           bigint                      NOT NULL,
    player_id         bigint                      NOT NULL,
    said_at           timestamp with time zone    NOT NULL DEFAULT now(),
    status            varchar(16),                                -- PROBABLE, NOTSTARTING; null: nothing is said of him any more
    lineup_order      smallint,                                   -- his place in the batting order, once ESPN has it
    PRIMARY KEY (game_id, player_id, said_at)
);

-- What he did. A row is there for everybody ESPN counts a game for: with no row he did not play, or only came in to field.
-- While the game isn't final it is the line so far.
CREATE TABLE IF NOT EXISTS mlb.player_games (
    player_id         bigint                      NOT NULL,
    game_id           bigint                      NOT NULL,
    day               date                        NOT NULL,       -- the game's
    team              varchar(8)                  NOT NULL,       -- the one he played it for
    line              jsonb                       NOT NULL DEFAULT '{}',
    updated_at        timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, game_id)
);
CREATE INDEX IF NOT EXISTS player_games_day ON mlb.player_games (day);

-- What ESPN expects of him over the rest of the season. ESPN keeps no old one, so each day's is kept here. A day without a
-- row is one on which nothing changed: the newest row up to a day is what ESPN said on it.
CREATE TABLE IF NOT EXISTS mlb.projections (
    player_id         bigint                      NOT NULL,
    day               date                        NOT NULL,       -- the lineup day it was said on; its year is the season
    line              jsonb                       NOT NULL DEFAULT '{}',  -- {}: nothing more is expected of him
    updated_at        timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, day)
);

-- The data platform writes the schema, and the backend and features read it, a table made later included (0102).
COMMENT ON SCHEMA mlb IS 'Baseball''s facts. The data platform writes it.';
GRANT USAGE ON SCHEMA mlb TO backend, data_platform, features;
GRANT SELECT ON ALL TABLES IN SCHEMA mlb TO backend, data_platform, features;
GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA mlb TO data_platform;
ALTER DEFAULT PRIVILEGES IN SCHEMA mlb GRANT SELECT ON TABLES TO backend, data_platform, features;
ALTER DEFAULT PRIVILEGES IN SCHEMA mlb GRANT INSERT, UPDATE, DELETE ON TABLES TO data_platform;
ALTER DEFAULT PRIVILEGES IN SCHEMA mlb GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO data_platform;
