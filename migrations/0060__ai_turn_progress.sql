-- Migration 0060: a running turn's progress on its conversation.
--
-- James (2026-12-04): leaving the AI tab while Dime answers should not lose
-- the answer. The turn already runs to the end and is written however the page
-- goes; what was missing is a way to see it before it is written. While one of
-- the user's turns runs, `pending` holds what it has shown so far: the user's
-- message, when it started, what Dime is doing, and the answer's text and
-- blocks. The turn rewrites it about once a second while anything changes, and
-- writing the turn clears it in the same transaction, so a reader sees either
-- the running turn or the stored one. It only counts while the claim
-- (`busy_until`) holds: a process that died mid-turn leaves nothing behind
-- once its claim lapses.

ALTER TABLE usr.ai_conversations ADD COLUMN IF NOT EXISTS pending jsonb;

COMMENT ON COLUMN usr.ai_conversations.pending IS
    'The user''s turn running now, as shown so far ({message, started_at, status, parts}); null when none runs';
