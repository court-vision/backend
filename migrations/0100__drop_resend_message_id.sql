-- Migration 0100: the alerts' log lets go of Resend's id for an email (the Backboard row `notification-service`).
--
-- gofer's notifier sends every email since 2026-12-28 and gives nobody that id. Neither service's model
-- (NotificationLog, in cv-core) has named the column since then, and nothing reads it.

ALTER TABLE usr.notification_log DROP COLUMN IF EXISTS resend_message_id;
