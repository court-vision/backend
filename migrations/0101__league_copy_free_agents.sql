-- Migration 0101: our copy of a league gets its free agents (the Backboard row `next-infra-project`, step 3).
--
-- Home reads a league from the copy now (services/league_reader.py), so that opening it asks ESPN nothing.
-- What it still lacked is the list of players no team has:
--
--   free_agents        ESPN's own entries, the most owned first, with no stat lines. Null until the first read
--   free_agents_etag   what ESPN marked that answer with, so that asking again costs next to nothing
--
-- And days_checked_at may be null now. A page that waits for a look at the league gets the league, its free
-- agents and the next day first; the days after are then owed a read, which the league's flow asks for next.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.league_copies
    ADD COLUMN IF NOT EXISTS free_agents      jsonb,
    ADD COLUMN IF NOT EXISTS free_agents_etag varchar(128),
    ALTER COLUMN days_checked_at DROP NOT NULL;
