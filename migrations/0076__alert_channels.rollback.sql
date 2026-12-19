-- Rollback 0076: every alert goes by the account's `delivery` again. The three
-- lineup-check toggles keep their defaults (harmless; the previous models write them).
--
-- Order: roll the code back first (backend AND data-platform on images from before
-- 0076), then run this. Both services' models select `channels`; while either still
-- runs the 0076 code, a read of the preferences fails without the column, and every
-- alert then emails (an Off pick is not honoured, a push pick is not pushed).
ALTER TABLE usr.notification_team_preferences DROP COLUMN IF EXISTS channels;
ALTER TABLE usr.notification_preferences DROP COLUMN IF EXISTS channels;
