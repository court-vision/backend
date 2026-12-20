-- Migration 0076: each alert goes by its own channel (the Notifications table).
--
-- Until now every alert went out one way, the account's `delivery` (0074): email, push or
-- both. `channels` holds a pick per kind of alert, {kind: off | email | push | both}, on the
-- account's preferences and on any team's override. The kinds are cv_core.alert_channels.KINDS
-- (lineup_alert, auto_lineup, daily_actions, scheduled_pickup, stream_lane, late_scratch,
-- dime_paused). A kind a team leaves out follows the account's pick, a kind the account leaves
-- out follows `delivery`, so NULL everywhere (every row today) changes nothing. `off` sends
-- nothing; the thing the alert reports on still happens.
--
-- The three lineup-check toggles (alert_benched_starters, alert_active_non_playing,
-- alert_injured_active) have been read by nothing since the lineup alert moved to the
-- backend's fill plan; the models stop naming them here. They get a default so a row the
-- models insert without them still goes in, and are dropped in a later migration once
-- neither service's running image names them (a drop takes two releases: README).

ALTER TABLE usr.notification_preferences
    ADD COLUMN IF NOT EXISTS channels jsonb;
ALTER TABLE usr.notification_preferences
    DROP CONSTRAINT IF EXISTS notification_preferences_channels_check;
ALTER TABLE usr.notification_preferences
    ADD CONSTRAINT notification_preferences_channels_check
    CHECK (channels IS NULL OR jsonb_typeof(channels) = 'object');

ALTER TABLE usr.notification_team_preferences
    ADD COLUMN IF NOT EXISTS channels jsonb;
ALTER TABLE usr.notification_team_preferences
    DROP CONSTRAINT IF EXISTS notification_team_preferences_channels_check;
ALTER TABLE usr.notification_team_preferences
    ADD CONSTRAINT notification_team_preferences_channels_check
    CHECK (channels IS NULL OR jsonb_typeof(channels) = 'object');

ALTER TABLE usr.notification_preferences ALTER COLUMN alert_benched_starters SET DEFAULT true;
ALTER TABLE usr.notification_preferences ALTER COLUMN alert_active_non_playing SET DEFAULT true;
ALTER TABLE usr.notification_preferences ALTER COLUMN alert_injured_active SET DEFAULT true;
