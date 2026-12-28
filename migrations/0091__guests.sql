-- Migration 0091: usr.guests, people looking at their league without an account (Backboard row
-- `open-without-sign-in`).
--
-- A guest is a user with one team, like anybody else, so every desk reads theirs the way it reads any
-- other. The row here says that it is a guest and holds the hash of the key their browser sends.
-- backend's services/guests.py writes it. A guest who stays away for 14 days is deleted by the daily
-- sweep, and deleting the user takes the row here, the team and whatever hangs off it.
--
-- Whatever goes through every team leaves guests out: `cv_core.db.saved_teams.of_an_account`.

CREATE TABLE IF NOT EXISTS usr.guests (
    user_id       integer                     PRIMARY KEY REFERENCES usr.users(user_id) ON DELETE CASCADE,
    token_hash    varchar(64)                 NOT NULL UNIQUE,      -- sha256; the key itself is never stored
    created_at    timestamp with time zone    NOT NULL DEFAULT now(),
    last_used_at  timestamp with time zone    NOT NULL DEFAULT now()    -- kept to within a few minutes
);

-- The daily sweep's question
CREATE INDEX IF NOT EXISTS guests_last_used_at ON usr.guests (last_used_at);

-- A team added takes its account's alert settings, so it was looked at once for when they are due
-- (migration 0073). A guest has none, and there would be nothing to do. Their row above is written first.
CREATE OR REPLACE FUNCTION ops.team_added_pre_game()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM usr.guests g WHERE g.user_id = NEW.user_id) THEN
        PERFORM ops.pre_game_look_now(NEW.team_id);
    END IF;
    RETURN NULL;
END;
$$;
