-- The column comes back empty: the ids it held are gone.
ALTER TABLE usr.notification_log ADD COLUMN IF NOT EXISTS resend_message_id character varying(100);
