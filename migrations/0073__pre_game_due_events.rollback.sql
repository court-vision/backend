-- Takes out 0073's pre-game triggers. The pre_game.due events already on the bus stay
-- (cron-runner's 15-minute clock, if it is back, does not read them).

DROP TRIGGER IF EXISTS team_added_pre_game ON usr.teams;
DROP TRIGGER IF EXISTS team_pre_game_changed ON usr.notification_team_preferences;
DROP TRIGGER IF EXISTS team_pre_game_written ON usr.notification_team_preferences;
DROP TRIGGER IF EXISTS account_pre_game_changed ON usr.notification_preferences;
DROP TRIGGER IF EXISTS account_pre_game_written ON usr.notification_preferences;

DROP FUNCTION IF EXISTS ops.team_added_pre_game();
DROP FUNCTION IF EXISTS ops.team_pre_game_changed();
DROP FUNCTION IF EXISTS ops.account_pre_game_changed();
DROP FUNCTION IF EXISTS ops.pre_game_look_now(integer);
