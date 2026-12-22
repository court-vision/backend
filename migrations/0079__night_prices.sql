-- Migration 0079: nba.night_prices, what the pricing engine said of a player's game that night,
-- each time it changed its mind (the Backboard row "Pricing model that tests and tunes itself").
--
-- The engine prices the league again whenever something it reads changes (a verdict, a note, a
-- schedule change), and keeps only its newest few states, in memory. This keeps what it said of
-- each player's game on the day: first as the morning stands, then every later price that moved
-- enough to matter, until his game tips off. gofer signals data-platform after the engine has
-- published (POST /v1/internal/night-prices), which reads the prices (the engine's POST
-- /v1/lines) and writes the rows. The dashboard's Model page sets them beside what he did.
--
-- Unlike nba.model_scores these rows can't be made again: a price that was not kept is gone.
-- `points` is the line at Court Vision's standard scoring; `line` holds the stats, so any other
-- scoring can be worked out later.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS nba.night_prices (
    game_date   date                        NOT NULL,
    player_id   integer                     NOT NULL,
    priced_at   timestamp with time zone    NOT NULL DEFAULT now(),
    team        varchar(8)                  NOT NULL,
    chance      double precision            NOT NULL,       -- that he plays
    minutes     double precision            NOT NULL,       -- if he plays
    points      double precision            NOT NULL,       -- if he plays, standard scoring
    line        jsonb                       NOT NULL,       -- if he plays, by stat
    state       bigint                      NOT NULL,       -- the engine's state it came from (its version)
    PRIMARY KEY (game_date, player_id, priced_at),
    CONSTRAINT night_prices_chance CHECK (chance >= 0 AND chance <= 1)
);
