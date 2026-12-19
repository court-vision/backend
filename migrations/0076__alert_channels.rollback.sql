-- Rollback 0076: every alert goes by the account's `delivery` again. The three
-- lineup-check toggles keep their defaults (harmless; the previous models write them).
ALTER TABLE usr.notification_team_preferences DROP COLUMN IF EXISTS channels;
ALTER TABLE usr.notification_preferences DROP COLUMN IF EXISTS channels;
