-- Rollback 0061: day-to-day goes back to being read as questionable.
UPDATE nba.availability_reports SET status = 'questionable' WHERE status = 'day_to_day';
UPDATE nba.player_availability SET verdict = 'questionable' WHERE verdict = 'day_to_day';
UPDATE nba.player_availability SET previous_verdict = 'questionable' WHERE previous_verdict = 'day_to_day';

ALTER TABLE nba.availability_reports DROP CONSTRAINT IF EXISTS availability_reports_status_check;
ALTER TABLE nba.availability_reports ADD CONSTRAINT availability_reports_status_check
    CHECK (status IN ('out', 'doubtful', 'questionable', 'probable', 'available', 'inactive', 'active'));

ALTER TABLE nba.player_availability DROP CONSTRAINT IF EXISTS player_availability_verdict_check;
ALTER TABLE nba.player_availability ADD CONSTRAINT player_availability_verdict_check
    CHECK (verdict IN ('out', 'doubtful', 'questionable', 'probable', 'available', 'unknown'));

ALTER TABLE nba.player_availability DROP CONSTRAINT IF EXISTS player_availability_previous_verdict_check;
ALTER TABLE nba.player_availability ADD CONSTRAINT player_availability_previous_verdict_check
    CHECK (previous_verdict IN ('out', 'doubtful', 'questionable', 'probable', 'available', 'unknown'));
