-- Migration 0132: the move an ask carries, and the user's approval of it (the Backboard row `dime-approved-moves`).
--
-- "At 3:30 pick up Ware for Green, but only if he isn't out." Until now Dime could look at 3:30 and not send: a move of its own
-- needs the team's Daily actions at AI, which also lets it make moves nobody named. Now the ask holds the one move the
-- user named (`move`: the players with their ids, the slots of a lineup, the day), checked when it is saved, and `approved_at` says
-- when the user pressed "Let Dime send it". Dime may then send that move, and only that one.
--
-- What Dime sends this way is filed under 'ask' in usr.autopilot_actions: it counts under no automation, and not toward
-- Dime's own limits, since the move is the user's.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.ai_asks ADD COLUMN IF NOT EXISTS move jsonb;
ALTER TABLE usr.ai_asks ADD COLUMN IF NOT EXISTS approved_at timestamptz;

ALTER TABLE usr.ai_asks DROP CONSTRAINT IF EXISTS ai_asks_approval_check;
ALTER TABLE usr.ai_asks ADD CONSTRAINT ai_asks_approval_check CHECK (approved_at IS NULL OR move IS NOT NULL);

COMMENT ON COLUMN usr.ai_asks.move IS 'The one move the ask comes down to, when the user named it (services/dime/ask_moves.py).';
COMMENT ON COLUMN usr.ai_asks.approved_at IS 'When the user let Dime send that move itself. Null: it waits as a chip.';

ALTER TABLE usr.autopilot_actions DROP CONSTRAINT IF EXISTS autopilot_actions_capability_check;
ALTER TABLE usr.autopilot_actions ADD CONSTRAINT autopilot_actions_capability_check
    CHECK (capability IN ('lineup', 'daily_actions', 'lanes', 'late_scratch', 'ask'));
