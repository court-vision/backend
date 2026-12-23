-- Rollback 0080: every terminal is signed out, and signs in again with `cv login`.

DROP TABLE IF EXISTS usr.cv_logins;
DROP TABLE IF EXISTS usr.cv_tokens;
