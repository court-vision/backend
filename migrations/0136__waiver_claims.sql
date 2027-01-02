-- Migration 0136: a scheduled pickup may put in a claim for a player on waivers (the Backboard row `waiver-claims`).
--
-- `claim_on_waivers` is its owner's word: when the player is still on waivers on the evening before the pickup's day, claim
-- him rather than wait until he clears. A won claim costs the team its place in the league's waiver order, so it is false for
-- every pickup that nobody was asked about, those scheduled before this among them.
--
-- `claim_id` is ESPN's own id for the claim, while it is in and after. It is what takes the claim back, and what names how it
-- ended.
--
-- Two more kinds of row in the log of moves: a claim put in, and one taken back.
--
-- A default that is a constant rewrites nothing, and the check reads a few thousand rows.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.scheduled_pickups
    ADD COLUMN IF NOT EXISTS claim_on_waivers boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS claim_id varchar(64);

COMMENT ON COLUMN usr.scheduled_pickups.claim_on_waivers IS
    'Put in a waiver claim if he is still on waivers the evening before, as agreed to when it was scheduled';
COMMENT ON COLUMN usr.scheduled_pickups.claim_id IS
    'The provider''s id for the waiver claim the pickup put in';

ALTER TABLE usr.roster_moves DROP CONSTRAINT IF EXISTS roster_moves_kind_check;

ALTER TABLE usr.roster_moves
    ADD CONSTRAINT roster_moves_kind_check
    CHECK (kind IN ('lineup', 'transaction', 'claim', 'claim_cancel'));
