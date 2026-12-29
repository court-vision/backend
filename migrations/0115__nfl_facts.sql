-- Migration 0115: the schema `nfl`, football's facts (the Backboard row `other-sports`).
--
-- Basketball's facts are in `nba`, football's here, and nothing about a user or a league in either. data-platform
-- writes these four tables: from ESPN's fantasy API every hour (who a player is and how he is, the schedule, ESPN's
-- projections) and from nflverse's public files every night (what happened, and the reports before it). The football
-- model in features reads them whole, and the backend reads the players and the games.
--
-- A player is ESPN's id, and a defense is -16000 less its ESPN team id. A team is ESPN's code of today (WSH, LAR,
-- JAX, LV, LAC), whatever it was called then. A season is the year it starts in, and a week is ESPN's scoring period,
-- 1 to 18: only the regular season is here. A stat line is {stat: count} by the keys of cv-core's
-- `cv_core/sports/nfl.py`, and a stat that isn't in it is zero.
--
-- No foreign keys: the two sources come at their own hours, and either can name a player or a game first.
-- Fifteen seasons are about 6,500 players, 4,000 games, 115,000 lines and 158,000 reports, some 60 MB.

SET LOCAL lock_timeout = '5s';

CREATE SCHEMA IF NOT EXISTS nfl;

CREATE TABLE IF NOT EXISTS nfl.players (
    id                bigint                      PRIMARY KEY,
    gsis_id           varchar(16),                            -- the league's own id, which nflverse goes by
    yahoo_id          varchar(16),
    name              text                        NOT NULL,
    name_normalized   text                        NOT NULL,   -- cv_core's normalize_name
    position          varchar(8)                  NOT NULL,   -- QB, RB (fullbacks too), WR, TE, K, D/ST
    team              varchar(8),                             -- today's; null: on no team
    birth_date        date,
    rookie_season     smallint,
    draft_pick        smallint,                               -- overall; null: undrafted, or not known
    injury_status     varchar(32),                            -- today's, in ESPN's word: ACTIVE, QUESTIONABLE, OUT, ...
    headshot_url      text,
    updated_at        timestamp with time zone    NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS players_name_normalized ON nfl.players (name_normalized);

CREATE TABLE IF NOT EXISTS nfl.games (
    id            bigint                      PRIMARY KEY,    -- ESPN's event id
    season        smallint                    NOT NULL,
    week          smallint                    NOT NULL,
    kickoff_at    timestamp with time zone    NOT NULL,
    home_team     varchar(8)                  NOT NULL,
    away_team     varchar(8)                  NOT NULL,
    home_score    smallint,                                   -- null until it is played
    away_score    smallint,
    status        smallint                    NOT NULL DEFAULT 1,     -- 1 to come, 2 on, 3 final
    period        smallint,
    clock         text,
    spread        double precision,                           -- points the home team is favored by; below zero, it isn't
    total         double precision,                           -- points both are expected to score
    roof          text,                                       -- outdoors, dome, closed, open
    updated_at    timestamp with time zone    NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS games_season_week ON nfl.games (season, week);
CREATE INDEX IF NOT EXISTS games_kickoff_at ON nfl.games (kickoff_at);

-- What he did. A row is there for everybody who took part in the game (a snap on offense or special teams, or any
-- stat), so no row means that he did not play, and an empty line that he did nothing that counts.
CREATE TABLE IF NOT EXISTS nfl.player_weeks (
    player_id     bigint                      NOT NULL,
    season        smallint                    NOT NULL,
    week          smallint                    NOT NULL,
    team          varchar(8)                  NOT NULL,       -- the one he played it for
    opponent      varchar(8)                  NOT NULL,
    position      varchar(8)                  NOT NULL,
    game_id       bigint                      NOT NULL,
    line          jsonb                       NOT NULL DEFAULT '{}',
    snap_share    double precision,                           -- of the offense's snaps, 0 to 1; null: not counted
    final         boolean                     NOT NULL DEFAULT false,     -- the game is over
    updated_at    timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, season, week)
);
CREATE INDEX IF NOT EXISTS player_weeks_season_week ON nfl.player_weeks (season, week);

-- What was known of him before the week's games. For the week that is on, nfl.players.injury_status can be hours newer.
CREATE TABLE IF NOT EXISTS nfl.week_reports (
    player_id       bigint                      NOT NULL,
    season          smallint                    NOT NULL,
    week            smallint                    NOT NULL,
    team            varchar(8)                  NOT NULL,
    position        varchar(8)                  NOT NULL,
    roster_status   varchar(8),                               -- ACT, INA (inactive on game day), RES, PUP, SUS, DEV, ...
    depth_rank      smallint,                                 -- his place at his position, 1 first
    report_status   varchar(16),                              -- Questionable, Doubtful, Out, and Probable before 2016
    practice        varchar(8),                               -- full, limited, none
    injury          text,                                     -- as the team's report names it
    starter         boolean,                                  -- quarterbacks only, once a starter is named
    espn_line       jsonb,                                    -- ESPN's projection; {}: nothing expected of him, null: not projected
    updated_at      timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, season, week)
);
CREATE INDEX IF NOT EXISTS week_reports_season_week ON nfl.week_reports (season, week);

-- The data platform writes the schema, and the backend and features read it, a table made later included. The three
-- roles are 0102's: made here too, so that it doesn't matter which of the two runs first.
COMMENT ON SCHEMA nfl IS 'The NFL''s facts. The data platform writes it.';
DO $$
DECLARE service text;
BEGIN
    FOREACH service IN ARRAY ARRAY['backend', 'data_platform', 'features'] LOOP
        BEGIN
            EXECUTE format('CREATE ROLE %I NOLOGIN', service);
        EXCEPTION WHEN duplicate_object OR unique_violation THEN
            NULL;
        END;
    END LOOP;
END $$;
GRANT USAGE ON SCHEMA nfl TO backend, data_platform, features;
GRANT SELECT ON ALL TABLES IN SCHEMA nfl TO backend, data_platform, features;
GRANT INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA nfl TO data_platform;
ALTER DEFAULT PRIVILEGES IN SCHEMA nfl GRANT SELECT ON TABLES TO backend, data_platform, features;
ALTER DEFAULT PRIVILEGES IN SCHEMA nfl GRANT INSERT, UPDATE, DELETE ON TABLES TO data_platform;
