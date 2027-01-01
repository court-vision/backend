-- Rollback 0134: the rooms of other sports go, since nothing could tell them from basketball's any more.

SET LOCAL lock_timeout = '5s';

DELETE FROM usr.draft_sessions WHERE sport <> 'nba';
COMMENT ON COLUMN usr.draft_picks.player_id IS NULL;
ALTER TABLE usr.draft_picks DROP CONSTRAINT IF EXISTS draft_picks_player_id_fkey;
ALTER TABLE usr.draft_picks ADD CONSTRAINT draft_picks_player_id_fkey
    FOREIGN KEY (player_id) REFERENCES nba.players (id) ON DELETE SET NULL;
DROP INDEX IF EXISTS usr.draft_sessions_user_espn_league_active_uq;
ALTER TABLE usr.draft_sessions DROP COLUMN IF EXISTS sport;
CREATE UNIQUE INDEX draft_sessions_user_espn_league_active_uq
    ON usr.draft_sessions (user_id, espn_league_id)
    WHERE status = 'active' AND espn_league_id IS NOT NULL;
