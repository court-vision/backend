-- Migration 0104: the password hashes from before Clerk go (the Backboard row `review-small-fixes`).
--
-- Clerk has signed everybody in since then, and no code reads either of these. James chose on 2026-12-28 to
-- delete them; that can't be undone, so there is no rollback file.
--
--   usr.verifications    sign-ups that waited for a code, each with an address and a hash. The table goes
--   usr.users.password   stays as an empty column: both services' User model (cv-core) still names it, so
--                        dropping it takes a release of cv-core and both services first (README, "Dropping a column")

DROP TABLE IF EXISTS usr.verifications;

UPDATE usr.users SET password = NULL WHERE password IS NOT NULL;
