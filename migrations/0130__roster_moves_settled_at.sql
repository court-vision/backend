-- Migration 0130: when a roster move was settled (the Backboard row `next-infra-project`, step 4b).
--
-- After a move, a page may be drawn from our copy of the league again only once ESPN has been asked about it since. Until now a
-- counter in Redis said that some move had been made somewhere, and every page of every league read ESPN itself for ten
-- seconds. Now the move log says it for the one league the move is in: a move is under way from created_at until
-- settled_at, which is the last that was heard of it.
--
-- Null for the moves from before, and for one whose process died while it was being sent.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.roster_moves ADD COLUMN IF NOT EXISTS settled_at timestamptz;

COMMENT ON COLUMN usr.roster_moves.settled_at IS 'When the last was heard of the move: ESPN took it or refused it, or its roster was read back.';
