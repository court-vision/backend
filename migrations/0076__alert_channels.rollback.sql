-- Rollback 0076: nothing is dropped. Code from before 0076 never names `channels`, so the
-- columns are harmless under it, and keeping them keeps every owner's picks: a rollback and
-- 0076 again (its statements are idempotent) brings the same picks back, and a service still
-- running the 0076 code keeps reading them while the rollback happens. Code from before 0076
-- sends every alert by the account's `delivery`, whatever the picks say. The three
-- lineup-check toggles keep their defaults (harmless; the previous models write them).
-- Dropping `channels` for good is a forward migration, once neither service's image names it
-- (a drop takes two releases: README).
SELECT 1;
