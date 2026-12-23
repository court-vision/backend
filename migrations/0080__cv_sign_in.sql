-- Migration 0080: signing in to cv, the terminal as a program of its own (the Backboard row
-- "Run cv in your own terminal").
--
-- `cv login` asks for a login, prints a short code and opens Court Vision's approve page. The
-- person approves it there, signed in, and the terminal is handed a token of its own, once.
--
-- usr.cv_logins: a login on its way: asked for, and not yet handed its token. The row goes when
-- the token is handed over, and an expired one the next time anybody starts a login. The short
-- code is what the person reads; the long one is the terminal's secret, kept only as a hash.
--
-- usr.cv_tokens: one row per terminal that is signed in. Only the token's hash is kept. Signing
-- out and revoking delete the row, so a token with no row is no token.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS usr.cv_logins (
    id serial PRIMARY KEY,
    device_hash char(64) NOT NULL UNIQUE,       -- sha256 of the terminal's long code
    code varchar(9) NOT NULL UNIQUE,            -- what the person reads: WDJB-MJHT
    name varchar(60) NOT NULL,                  -- what the terminal calls its computer
    status varchar(8) NOT NULL DEFAULT 'pending',
    -- Who approved or denied it
    user_id integer REFERENCES usr.users (user_id) ON DELETE CASCADE,
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    expires_at timestamp with time zone NOT NULL,
    CONSTRAINT cv_logins_status CHECK (status IN ('pending', 'approved', 'denied')),
    CONSTRAINT cv_logins_answered CHECK (status = 'pending' OR user_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS cv_logins_expires_at ON usr.cv_logins (expires_at);

CREATE TABLE IF NOT EXISTS usr.cv_tokens (
    id serial PRIMARY KEY,
    user_id integer NOT NULL REFERENCES usr.users (user_id) ON DELETE CASCADE,
    token_hash char(64) NOT NULL UNIQUE,        -- sha256 of the token
    name varchar(60) NOT NULL,
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    -- Kept to within a few minutes; a token nobody uses for 90 days stops working
    last_used_at timestamp with time zone NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS cv_tokens_user_id ON usr.cv_tokens (user_id);
