-- Rollback 0098: the free agents are read again if it comes back.

UPDATE usr.league_copies SET days_checked_at = checked_at WHERE days_checked_at IS NULL;
ALTER TABLE usr.league_copies ALTER COLUMN days_checked_at SET NOT NULL;
ALTER TABLE usr.league_copies DROP COLUMN IF EXISTS free_agents_etag;
ALTER TABLE usr.league_copies DROP COLUMN IF EXISTS free_agents;
