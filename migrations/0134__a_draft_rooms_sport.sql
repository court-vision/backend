-- Migration 0134: a draft room says its sport (the Backboard row `baseball`).
--
-- Most rooms learn it from their league. One without a league can't, nor can a room that will adopt the league its draft
-- belongs to, so it is stored, as a league's is (0085).
--
-- ESPN numbers each sport's leagues on their own, so the draft a room follows is its sport and its number together: one
-- active room per user for each.
--
-- A pick's `player_id` is our id for the player in the room's sport: `nba.players` in basketball, `mlb.players` (ESPN's own
-- ids) in baseball. So it no longer points to one table. Nothing has ever deleted a player it pointed to.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.draft_sessions ADD COLUMN IF NOT EXISTS sport varchar(8) NOT NULL DEFAULT 'nba';

-- Under the same name, which is what the service tells a link taken twice by
DROP INDEX IF EXISTS usr.draft_sessions_user_espn_league_active_uq;
CREATE UNIQUE INDEX draft_sessions_user_espn_league_active_uq
    ON usr.draft_sessions (user_id, sport, espn_league_id)
    WHERE status = 'active' AND espn_league_id IS NOT NULL;

ALTER TABLE usr.draft_picks DROP CONSTRAINT IF EXISTS draft_picks_player_id_fkey;
COMMENT ON COLUMN usr.draft_picks.player_id IS 'Our id for him in the room''s sport: nba.players.id, or mlb.players.id, which is ESPN''s';
