-- Rollback 0097: the builds before it don't know the column.

ALTER TABLE usr.ai_checkins DROP COLUMN IF EXISTS runs;
