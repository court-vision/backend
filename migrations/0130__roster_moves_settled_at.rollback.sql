SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.roster_moves DROP COLUMN IF EXISTS settled_at;
