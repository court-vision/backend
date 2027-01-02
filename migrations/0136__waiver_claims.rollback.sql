-- Rollback 0136: no scheduled pickup puts in a claim. A claim that is in at ESPN stays in: take it back first.
--
-- What the log says of claims stays too: the older check comes back NOT VALID, so Postgres skips those rows and checks
-- every new one. Applying 0136 again adds the wider one.

ALTER TABLE usr.roster_moves DROP CONSTRAINT IF EXISTS roster_moves_kind_check;
ALTER TABLE usr.roster_moves ADD CONSTRAINT roster_moves_kind_check CHECK (kind IN ('lineup', 'transaction')) NOT VALID;

ALTER TABLE usr.scheduled_pickups
    DROP COLUMN IF EXISTS claim_id,
    DROP COLUMN IF EXISTS claim_on_waivers;
