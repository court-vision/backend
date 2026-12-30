-- Migration 0120: signing in to the iPhone app (the Backboard row "iPhone app in React Native").
--
-- The app opens Court Vision's own page in the system's sign-in sheet. The person says yes there,
-- signed in, and the page hands the app a code, which the app trades for a key of its own, once.
--
-- usr.app_sign_ins: a sign-in on its way: allowed, and its code not yet traded. The row goes when the
-- code is traded, and an unused one the next time anybody signs in. The code is kept only as a hash,
-- and so is the secret the app made before it asked (`challenge`), which the code is no good without.
--
-- usr.cv_tokens holds the app's keys beside the terminals': both are a device that is signed in, are
-- listed and ended by the account they are of, and stop working after 90 days unused. `kind` says which
-- it is. The build before this one writes no kind, and only signs terminals in.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.cv_tokens ADD COLUMN IF NOT EXISTS kind varchar(8) NOT NULL DEFAULT 'terminal';
ALTER TABLE usr.cv_tokens DROP CONSTRAINT IF EXISTS cv_tokens_kind;
ALTER TABLE usr.cv_tokens ADD CONSTRAINT cv_tokens_kind CHECK (kind IN ('terminal', 'app'));

CREATE TABLE IF NOT EXISTS usr.app_sign_ins (
    id serial PRIMARY KEY,
    user_id integer NOT NULL REFERENCES usr.users (user_id) ON DELETE CASCADE,
    code_hash char(64) NOT NULL UNIQUE,         -- sha256 of the code the page hands over
    challenge varchar(43) NOT NULL,             -- sha256 of the app's secret, as RFC 7636 writes it (S256)
    name varchar(60) NOT NULL,                  -- what the app calls its phone
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    expires_at timestamp with time zone NOT NULL
);

CREATE INDEX IF NOT EXISTS app_sign_ins_expires_at ON usr.app_sign_ins (expires_at);
