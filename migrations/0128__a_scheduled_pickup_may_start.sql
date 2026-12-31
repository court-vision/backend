-- Migration 0128: a pickup scheduled for a later day may start over a starter with no game (the Backboard row
-- `start-scheduled-pickup`).
--
-- The box on the Week desk's tray: on a full lineup he takes the spot of a starter who doesn't play that day, where he
-- would otherwise join the bench. False for every pickup scheduled before it, and for a stream lane's, which goes by
-- the team's auto-lineup and not by this.
--
-- A default that is a constant rewrites nothing.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.scheduled_pickups
    ADD COLUMN IF NOT EXISTS start_over_idle boolean NOT NULL DEFAULT false;

COMMENT ON COLUMN usr.scheduled_pickups.start_over_idle IS
    'On a full lineup he starts over a starter with no game that day, as asked when it was scheduled';
