-- Rollback 0120: every phone is signed out. The terminals stay signed in.

DROP TABLE IF EXISTS usr.app_sign_ins;
DELETE FROM usr.cv_tokens WHERE kind = 'app';
ALTER TABLE usr.cv_tokens DROP CONSTRAINT IF EXISTS cv_tokens_kind;
ALTER TABLE usr.cv_tokens DROP COLUMN IF EXISTS kind;
