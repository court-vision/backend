-- Migration 0127: who else may see our copy of a league (the Backboard row `next-infra-project`).
--
-- One read of ESPN is kept for everybody in a league, with whichever sign-in made it. Until now only that account's pages
-- were drawn from the copy, and the others in the league read ESPN themselves. Now the data platform also asks ESPN, every
-- few minutes, whether each other account's sign-in reads the league, and notes the answer here. A page is drawn from the
-- copy when the answer was yes in the last hour (cv_core/db/league_copy.py).

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS league.league_readers (
    team_id    integer                  PRIMARY KEY REFERENCES usr.teams (team_id) ON DELETE CASCADE,
    league_id  integer                  NOT NULL REFERENCES usr.leagues (id) ON DELETE CASCADE,
    reads      boolean                  NOT NULL,
    asked_at   timestamp with time zone NOT NULL
);

-- Deleting a league looks for them
CREATE INDEX IF NOT EXISTS league_readers_league ON league.league_readers (league_id);
