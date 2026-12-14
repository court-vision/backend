-- Migration 0073: pre-game on due events (the indirect-triggers sweep's second chunk).
--
-- Until now cron-runner asked the data platform's pre-game route every 15 minutes from
-- 13:00 to 01:45 UTC (52 calls a day, 49 of which did nothing): the route opened a window
-- 150 minutes before the night's first tip, and the lineup alerts and daily actions each
-- looked at every team for one whose time had come. Each team's times are known ahead:
-- its daily actions from the window's opening to the first tip, its lineup alert from its
-- own minutes before the first tip to 15 minutes before it. Now each team holds its next
-- pre-game time on the bus, and cron-runner calls the route then, naming the team.
--
-- Kind: pre_game.due {teams}. The data platform writes it after each look at a team (the
-- next time something is due for it: the alert's time, a retry 15 minutes after a failed
-- run, or the next game day's first one) and cancels it when nothing is switched on. What
-- the time rests on records it here, due at once, so the team is looked at again:
-- - the account's or the team's lineup alerts, alert minutes or daily actions level
--   changing (usr.notification_preferences names every team of the user,
--   usr.notification_team_preferences its team);
-- - a team added (its account's settings apply to it).
-- A change of schedule (schedule.changed, migration 0066) is sent to the job as it is.
--
-- One pre_game.due with no teams, due now, has the route look at every team once, which
-- starts each team's times when cron-runner's 15-minute clock goes.

-- A team's next pre-game look is now (the route works out what is due).
CREATE OR REPLACE FUNCTION ops.pre_game_look_now(p_team_id integer)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT ops.emit_due('pre_game.due', jsonb_build_object('teams', jsonb_build_array(p_team_id)), now());
$$;

-- usr.notification_preferences: the account's settings apply to every team of the user
-- that has no value of its own, so each of them is looked at again.
CREATE OR REPLACE FUNCTION ops.account_pre_game_changed()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    uid integer := CASE WHEN TG_OP = 'DELETE' THEN OLD.user_id ELSE NEW.user_id END;
BEGIN
    PERFORM ops.pre_game_look_now(t.team_id) FROM usr.teams t WHERE t.user_id = uid;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS account_pre_game_written ON usr.notification_preferences;
CREATE TRIGGER account_pre_game_written
    AFTER INSERT OR DELETE ON usr.notification_preferences
    FOR EACH ROW
    EXECUTE FUNCTION ops.account_pre_game_changed();

-- A save that writes the same values is not a change.
DROP TRIGGER IF EXISTS account_pre_game_changed ON usr.notification_preferences;
CREATE TRIGGER account_pre_game_changed
    AFTER UPDATE OF lineup_alerts_enabled, alert_minutes_before, daily_actions_level
    ON usr.notification_preferences
    FOR EACH ROW
    WHEN (OLD.lineup_alerts_enabled IS DISTINCT FROM NEW.lineup_alerts_enabled
          OR OLD.alert_minutes_before IS DISTINCT FROM NEW.alert_minutes_before
          OR OLD.daily_actions_level IS DISTINCT FROM NEW.daily_actions_level)
    EXECUTE FUNCTION ops.account_pre_game_changed();

-- usr.notification_team_preferences: the team's own values.
CREATE OR REPLACE FUNCTION ops.team_pre_game_changed()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM ops.pre_game_look_now(CASE WHEN TG_OP = 'DELETE' THEN OLD.team_id ELSE NEW.team_id END);
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS team_pre_game_written ON usr.notification_team_preferences;
CREATE TRIGGER team_pre_game_written
    AFTER INSERT OR DELETE ON usr.notification_team_preferences
    FOR EACH ROW
    EXECUTE FUNCTION ops.team_pre_game_changed();

DROP TRIGGER IF EXISTS team_pre_game_changed ON usr.notification_team_preferences;
CREATE TRIGGER team_pre_game_changed
    AFTER UPDATE OF lineup_alerts_enabled, alert_minutes_before, daily_actions_level
    ON usr.notification_team_preferences
    FOR EACH ROW
    WHEN (OLD.lineup_alerts_enabled IS DISTINCT FROM NEW.lineup_alerts_enabled
          OR OLD.alert_minutes_before IS DISTINCT FROM NEW.alert_minutes_before
          OR OLD.daily_actions_level IS DISTINCT FROM NEW.daily_actions_level)
    EXECUTE FUNCTION ops.team_pre_game_changed();

-- usr.teams: a team added takes its account's settings.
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

DROP TRIGGER IF EXISTS team_added_pre_game ON usr.teams;
CREATE TRIGGER team_added_pre_game
    AFTER INSERT ON usr.teams
    FOR EACH ROW
    EXECUTE FUNCTION ops.team_added_pre_game();

-- Every team, once: the route looks at each and sets its times.
SELECT ops.emit_due('pre_game.due', '{}'::jsonb, now());
