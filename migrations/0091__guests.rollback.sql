-- Rollback 0091: every guest goes, with their team. Their browser finds its key refused and asks for the
-- league again.

CREATE OR REPLACE FUNCTION ops.team_added_pre_game()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM ops.pre_game_look_now(NEW.team_id);
    RETURN NULL;
END;
$$;

DELETE FROM usr.users WHERE user_id IN (SELECT user_id FROM usr.guests);
DROP TABLE IF EXISTS usr.guests;
