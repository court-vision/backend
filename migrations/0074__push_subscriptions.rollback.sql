-- Takes out 0074's push alerts: the devices and the account's delivery choice (alerts email again).

ALTER TABLE usr.notification_preferences DROP CONSTRAINT IF EXISTS notification_preferences_delivery_check;
ALTER TABLE usr.notification_preferences DROP COLUMN IF EXISTS delivery;
DROP TABLE IF EXISTS usr.push_subscriptions;
