-- Rollback 0126: every phone only reads again. All of them stay signed in.

ALTER TABLE usr.cv_tokens DROP COLUMN IF EXISTS may_move;
ALTER TABLE usr.app_sign_ins DROP COLUMN IF EXISTS may_move;
