-- Migration 0061: day-to-day as its own availability verdict.
--
-- James (2026-12-05): ESPN's day-to-day is a player somewhere between out and
-- playing, so it gets its own word instead of being read as questionable. The
-- data platform's resolver keeps it when the news names no status for the game
-- and sharpens it to doubtful, questionable, probable or out when it does; the
-- live prices read it as an even chance (cv_core.availability). ESPN's injury
-- list reports it as its own status too. 0059 is the precedent for the CHECK swap.

ALTER TABLE nba.availability_reports DROP CONSTRAINT IF EXISTS availability_reports_status_check;
ALTER TABLE nba.availability_reports ADD CONSTRAINT availability_reports_status_check
    CHECK (status IN ('out', 'doubtful', 'questionable', 'day_to_day', 'probable', 'available', 'inactive', 'active'));

ALTER TABLE nba.player_availability DROP CONSTRAINT IF EXISTS player_availability_verdict_check;
ALTER TABLE nba.player_availability ADD CONSTRAINT player_availability_verdict_check
    CHECK (verdict IN ('out', 'doubtful', 'questionable', 'day_to_day', 'probable', 'available', 'unknown'));

ALTER TABLE nba.player_availability DROP CONSTRAINT IF EXISTS player_availability_previous_verdict_check;
ALTER TABLE nba.player_availability ADD CONSTRAINT player_availability_previous_verdict_check
    CHECK (previous_verdict IN ('out', 'doubtful', 'questionable', 'day_to_day', 'probable', 'available', 'unknown'));
