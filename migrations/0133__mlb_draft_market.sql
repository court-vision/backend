-- Migration 0133: whom ESPN says to draft in baseball, and when its drafts take him (the Backboard row `baseball`).
--
-- ESPN ranks everybody twice, for points leagues and for category leagues, and keeps no old list, so each day's is kept here.
-- As in `mlb.projections`, a day without a row is one on which nothing changed: the newest row up to a day is what ESPN said
-- on it, and its year is the season. data-platform writes it (the grants are 0125's). Some 3,000 players once, then a few
-- hundred rows a day while leagues draft.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS mlb.draft_market (
    player_id             bigint                      NOT NULL,
    day                   date                        NOT NULL,       -- the lineup day it was said on
    overall_rank          integer,                                    -- on the list for points leagues
    auction_value         smallint,                                   -- what ESPN would pay for him there, of $260
    roto_rank             integer,                                    -- on the list for category leagues
    roto_auction_value    smallint,
    adp                   real,                                       -- the pick its drafts take him at; null: none do
    updated_at            timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, day)
);
