-- Rollback 0060: running turns are no longer shown before they are written.
ALTER TABLE usr.ai_conversations DROP COLUMN IF EXISTS pending;
