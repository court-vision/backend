-- The column comes back as 0081 left it, 'restate' on every row: what a build from before 0095 needs to find.
ALTER TABLE usr.scheduled_pickups
    ADD COLUMN IF NOT EXISTS timed_by text NOT NULL DEFAULT 'restate';
ALTER TABLE usr.scheduled_pickups DROP CONSTRAINT IF EXISTS scheduled_pickups_timed_by_check;
ALTER TABLE usr.scheduled_pickups
    ADD CONSTRAINT scheduled_pickups_timed_by_check CHECK (timed_by IN ('events', 'restate'));
