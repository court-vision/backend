-- Migration 0080: nba.game_plays and nba.game_play_feeds, every play of a game (the Backboard
-- row "Play-by-play in Scout's game view").
--
-- data-platform keeps a game's plays as the NBA's play-by-play file has them: while the game is
-- on, when gofer says they are due, and once more after the night, for the NBA's corrections. The
-- file is rewritten as it goes: a play is edited, or taken back and entered again under another
-- number, minutes later. So a game is always stored whole, and a play the file no longer has is
-- deleted here too.
--
-- nba.game_plays: one row a play. `position` is its place in the game (the file's own order,
-- which a late entry keeps); `play_id` only names it. `player_id` is whose play it is, `players`
-- everyone in it (the assister, the fouled), which is what a feed filtered to some players reads.
-- `words` says what happened without the player's name, `note` what goes beside it.
--
-- nba.game_play_feeds: one row a game that has been read. `rev` goes up by one each time the
-- stored plays change, in the same transaction, so a reader that has rev 41 and is handed the
-- change to 42 knows it missed nothing. `final` is set once the file says the game ended. `etag`
-- and `last_modified` are the file's, sent back so that an unchanged file is not sent again.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS nba.game_play_feeds (
    game_id         varchar(20)                 PRIMARY KEY,
    game_date       date                        NOT NULL,
    rev             integer                     NOT NULL,
    final           boolean                     NOT NULL,
    etag            text,
    last_modified   timestamp with time zone,
    updated_at      timestamp with time zone    NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS game_play_feeds_game_date ON nba.game_play_feeds (game_date);

CREATE TABLE IF NOT EXISTS nba.game_plays (
    game_id     varchar(20)                 NOT NULL REFERENCES nba.game_play_feeds (game_id) ON DELETE CASCADE,
    play_id     integer                     NOT NULL,       -- the NBA's action number
    position    bigint                      NOT NULL,       -- its place in the game
    period      smallint                    NOT NULL,
    clock       varchar(20)                 NOT NULL,       -- left in the period, 'PT07M20.00S'
    happened_at timestamp with time zone,
    kind        text                        NOT NULL,       -- the NBA's word: 2pt, 3pt, rebound, ...
    team        varchar(8),                                 -- NULL for the game's own (a period's end)
    player_id   integer,
    player      text,                                       -- as the NBA shortens it, 'V. Wembanyama'
    players     integer[]                   NOT NULL DEFAULT '{}',
    words       text                        NOT NULL,
    note        text,
    made        boolean,                                    -- a shot's or a free throw's; else NULL
    points      smallint                    NOT NULL DEFAULT 0,
    home_score  smallint                    NOT NULL,       -- after it
    away_score  smallint                    NOT NULL,
    PRIMARY KEY (game_id, play_id)
);
