-- Migration 0074: push alerts (phone screens step 2b).
--
-- The alerts that email today (lineup alerts, auto-lineup summaries, daily actions,
-- scheduled pickups, stream lanes, late scratches, Dime pausing itself) can also arrive
-- as web push notifications on the devices a user turns them on for.
--
-- usr.push_subscriptions: one row per browser that turned push on (its PushSubscription:
-- the push service's endpoint and the browser's two keys). The endpoint is the device's
-- identity: the same browser subscribing again replaces its row, and a push service
-- answering 404 or 410 means the row is dropped. A user's rows go with the user.
--
-- usr.notification_preferences.delivery: how the account's alerts go out, email, push or
-- both. NULL until the account picks one, which emails; the first device to turn push on
-- for an account that never picked sets both (the step 2 plan James approved 2026-12-15:
-- nothing that emailed stops), once, so a later device never overrides a choice. Push with
-- no device left emails. Per account, not per team: devices belong to the person.

CREATE TABLE IF NOT EXISTS usr.push_subscriptions (
    id serial PRIMARY KEY,
    user_id integer NOT NULL REFERENCES usr.users (user_id) ON DELETE CASCADE,
    endpoint text NOT NULL UNIQUE,
    p256dh text NOT NULL,
    auth text NOT NULL,
    -- What the Account desk calls the device ("iPhone", "Chrome on Mac"), from the browser
    label varchar(80),
    created_at timestamp NOT NULL DEFAULT now(),
    -- The last push a push service accepted for it
    last_sent_at timestamp,
    -- Pushes that failed in a row without the push service saying the device is gone
    failures integer NOT NULL DEFAULT 0,
    last_error text
);

CREATE INDEX IF NOT EXISTS push_subscriptions_user_id ON usr.push_subscriptions (user_id);

ALTER TABLE usr.notification_preferences
    ADD COLUMN IF NOT EXISTS delivery varchar(8);
ALTER TABLE usr.notification_preferences
    DROP CONSTRAINT IF EXISTS notification_preferences_delivery_check;
ALTER TABLE usr.notification_preferences
    ADD CONSTRAINT notification_preferences_delivery_check
    CHECK (delivery IN ('email', 'push', 'both'));
