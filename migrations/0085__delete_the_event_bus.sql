-- transactional: false
-- Migration 0085: the event bus goes (Backboard row restate-flows, step 6).
--
-- The writes that a job reacts to were rows in ops.events, recorded by triggers and by the services, and
-- gofer listened for them (migrations 0066 to 0075). Every one of those jobs is a durable flow on Restate
-- now (0077, 0081, 0083): the flow that makes a change tells whoever it concerns, and holds the timer for
-- what is due later. Nothing records, reads or listens for an event any more, so the triggers, their
-- functions and the three tables go. What they held is history: each table keeps two weeks.
--
-- ****  GOES LAST. gofer stops listening and data-platform stops calling ops.emit_event and          ****
-- ****  ops.emit_due first: a build of either from before step 6 fails once this has run. This       ****
-- ****  backend's own code from step 5 on names nothing here, so its previous image is not affected. ****
--
-- One statement at a time, each committed by itself (the first line), so no lock is held while the next is
-- waited for: the tables with a trigger are written all day, some of them in one transaction with another,
-- and a transaction over all of them could deadlock with a pipeline's. Triggers first, then what they
-- called. A lock that isn't there within 5 s fails the startup, as in 0033; the next start goes on from
-- where this one stopped (every statement is safe to run again).
--
-- usr.scheduled_pickups.timed_by (0077) has no reader or writer from this release on. The column itself
-- goes in a later one, once this build is the one running (migrations/README.md, "Dropping a column takes
-- two releases"). ops.request_timings, ops.browser_timings and ops.optimizer_shadows are not the bus's, and
-- stay, with the USAGE on the schema that 0067 granted.

SET lock_timeout = '5s';

-- ---- the triggers, a table at a time ---------------------------------------------------------------

DROP TRIGGER IF EXISTS player_availability_inserted ON nba.player_availability;
DROP TRIGGER IF EXISTS player_availability_updated ON nba.player_availability;
DROP TRIGGER IF EXISTS games_inserted ON nba.games;
DROP TRIGGER IF EXISTS games_updated ON nba.games;
DROP TRIGGER IF EXISTS games_deleted ON nba.games;
DROP TRIGGER IF EXISTS player_profiles_team_inserted ON nba.player_profiles;
DROP TRIGGER IF EXISTS player_profiles_team_updated ON nba.player_profiles;
DROP TRIGGER IF EXISTS projection_adjustments_inserted ON nba.projection_adjustments;
DROP TRIGGER IF EXISTS projection_adjustments_updated ON nba.projection_adjustments;
DROP TRIGGER IF EXISTS player_projections_inserted ON nba.player_projections;
DROP TRIGGER IF EXISTS player_projections_updated ON nba.player_projections;
DROP TRIGGER IF EXISTS daily_rankings_inserted ON nba.daily_rankings;
DROP TRIGGER IF EXISTS daily_rankings_updated ON nba.daily_rankings;
DROP TRIGGER IF EXISTS news_item_players_stored ON nba.news_item_players;
DROP TRIGGER IF EXISTS autopilot_checkin_due ON usr.autopilot;
DROP TRIGGER IF EXISTS ai_checkin_due ON usr.ai_checkins;
DROP TRIGGER IF EXISTS team_added_pre_game ON usr.teams;
DROP TRIGGER IF EXISTS account_pre_game_written ON usr.notification_preferences;
DROP TRIGGER IF EXISTS account_pre_game_changed ON usr.notification_preferences;
DROP TRIGGER IF EXISTS team_pre_game_written ON usr.notification_team_preferences;
DROP TRIGGER IF EXISTS team_pre_game_changed ON usr.notification_team_preferences;

-- ---- the tables (and the trigger on ops.events with it) ---------------------------------------------

DROP TABLE IF EXISTS ops.event_answers;
DROP TABLE IF EXISTS ops.events_handled;
DROP TABLE IF EXISTS ops.events;

-- ---- the functions ----------------------------------------------------------------------------------

DROP FUNCTION IF EXISTS ops.player_availability_changed();
DROP FUNCTION IF EXISTS ops.games_changed();
DROP FUNCTION IF EXISTS ops.player_profiles_team_changed();
DROP FUNCTION IF EXISTS ops.projection_adjustments_changed();
DROP FUNCTION IF EXISTS ops.player_projections_stored();
DROP FUNCTION IF EXISTS ops.daily_rankings_stored();
DROP FUNCTION IF EXISTS ops.news_item_players_stored();
DROP FUNCTION IF EXISTS ops.dime_verdicts();
DROP FUNCTION IF EXISTS ops.dime_hears(integer);
DROP FUNCTION IF EXISTS ops.autopilot_checkin_due();
DROP FUNCTION IF EXISTS ops.ai_checkin_due();
DROP FUNCTION IF EXISTS ops.ai_team_freed(integer, timestamp with time zone);
DROP FUNCTION IF EXISTS ops.team_added_pre_game();
DROP FUNCTION IF EXISTS ops.account_pre_game_changed();
DROP FUNCTION IF EXISTS ops.team_pre_game_changed();
DROP FUNCTION IF EXISTS ops.pre_game_look_now(integer);
DROP FUNCTION IF EXISTS ops.emit_due(text, jsonb, timestamp with time zone);
DROP FUNCTION IF EXISTS ops.cancel_due(text, jsonb);
DROP FUNCTION IF EXISTS ops.emit_event(text, jsonb);

-- ---- what the columns that stay are for now ----------------------------------------------------------

COMMENT ON COLUMN usr.autopilot.next_checkin_at IS
    'When the team''s scheduled check-ins are next looked at: its Team object''s timer; written by the backend.';
COMMENT ON COLUMN usr.ai_checkins.stale_at IS
    'When a running check-in counts as dead (its process went) and is failed as stale, at a look at its team.';
COMMENT ON TABLE usr.autopilot_rosters IS
    'Each team''s players (NBA ids) as Dime last read them from ESPN (services/ai/events.py): whose news and '
    'verdicts it hears (usr.dime_teams_of_players, usr.dime_teams_of_news; migration 0083).';

RESET lock_timeout;
