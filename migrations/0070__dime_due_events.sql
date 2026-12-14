-- Migration 0070: Dime's asks and check-ins on due events (the trigger runner's step 4b).
--
-- Until now cron-runner asked the backend every minute whether an ask was due (dime-asks,
-- about 1,440 calls a day) and every quarter hour whether a check-in was (dime-checkins,
-- 96), and the asks' minute also failed the check-ins a dead process left running. Nearly
-- every call found nothing. As with the pickups (migration 0069), the time on the row is
-- now the trigger: each row records a due event (ops.emit_due) at its own time, and
-- cron-runner calls the job then, naming the rows.
--
-- Kinds:
-- - ask.due {asks}: a pending usr.ai_asks row, due at its time.
-- - checkin.due {teams}: a switched-on usr.autopilot row, at its next look
--   (next_checkin_at), which the backend writes after each look: the next scheduled
--   check-in's time (morning, pre-lock, the night follow-up), or, while a check-in runs on
--   the team and another is due, that check-in's stale time.
-- - checkin.stale {checkins}: a running usr.ai_checkins row, at the time it counts as dead
--   (stale_at: its turn's deadline and a margin, written when it is claimed). One that
--   finishes first cancels it, so the event is sent only when a process died.
--
-- A check-in leaving `running` (it finished, failed, was swept as stale, or was dropped
-- before its turn began) frees its team, and what waited for it goes now: the team's asks
-- that fell due meanwhile, and the scheduled check-in whose look was set to this one's
-- stale time. Each is put back on the bus by writing its time to itself, so the row's own
-- trigger records the event (the same requeue a run uses).

ALTER TABLE usr.autopilot ADD COLUMN IF NOT EXISTS next_checkin_at timestamp with time zone;
ALTER TABLE usr.ai_checkins ADD COLUMN IF NOT EXISTS stale_at timestamp with time zone;

COMMENT ON COLUMN usr.autopilot.next_checkin_at IS
    'When the team''s scheduled check-ins are next looked at (checkin.due); written by the backend.';
COMMENT ON COLUMN usr.ai_checkins.stale_at IS
    'When a running check-in counts as dead (its process went) and is failed as stale (checkin.stale).';

-- usr.ai_asks: a pending ask is due at its time; any other state is not due.
CREATE OR REPLACE FUNCTION ops.ai_ask_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    k jsonb := jsonb_build_object('asks', jsonb_build_array(NEW.id));
BEGIN
    IF NEW.state = 'pending' THEN
        PERFORM ops.emit_due('ask.due', k, NEW.due_at);
    ELSE
        PERFORM ops.cancel_due('ask.due', k);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS ai_ask_due ON usr.ai_asks;
CREATE TRIGGER ai_ask_due
    AFTER INSERT OR UPDATE OF state, due_at ON usr.ai_asks
    FOR EACH ROW
    EXECUTE FUNCTION ops.ai_ask_due();

-- usr.autopilot: a switched-on team with a next look is due then; a paused team, or one with
-- nothing ahead, is not. Switching check-ins on (or resuming them) writes next_checkin_at too.
CREATE OR REPLACE FUNCTION ops.autopilot_checkin_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    k jsonb := jsonb_build_object('teams', jsonb_build_array(NEW.team_id));
BEGIN
    IF NEW.paused_at IS NULL AND NEW.next_checkin_at IS NOT NULL THEN
        PERFORM ops.emit_due('checkin.due', k, NEW.next_checkin_at);
    ELSE
        PERFORM ops.cancel_due('checkin.due', k);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS autopilot_checkin_due ON usr.autopilot;
CREATE TRIGGER autopilot_checkin_due
    AFTER INSERT OR UPDATE OF paused_at, next_checkin_at ON usr.autopilot
    FOR EACH ROW
    EXECUTE FUNCTION ops.autopilot_checkin_due();

-- A team's check-in left `running`: what waited for it goes now. `p_stale_at` is that check-in's
-- stale time, which the backend wrote as the team's next look when a scheduled check-in fell due
-- while it ran (services/ai/checkins.py `next_look`).
CREATE OR REPLACE FUNCTION ops.ai_team_freed(p_team_id integer, p_stale_at timestamp with time zone)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE usr.ai_asks SET due_at = due_at
    WHERE team_id = p_team_id AND state = 'pending' AND due_at <= now();
    IF p_stale_at IS NOT NULL THEN
        UPDATE usr.autopilot SET next_checkin_at = now()
        WHERE team_id = p_team_id AND paused_at IS NULL AND next_checkin_at = p_stale_at;
    END IF;
END;
$$;

-- usr.ai_checkins: a running check-in is due to be swept at its stale time; any other state is
-- not, and leaving `running` frees the team.
CREATE OR REPLACE FUNCTION ops.ai_checkin_due()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM ops.cancel_due('checkin.stale', jsonb_build_object('checkins', jsonb_build_array(OLD.id)));
        IF OLD.state = 'running' THEN
            PERFORM ops.ai_team_freed(OLD.team_id, OLD.stale_at);
        END IF;
        RETURN NULL;
    END IF;
    IF NEW.state = 'running' AND NEW.stale_at IS NOT NULL THEN
        PERFORM ops.emit_due('checkin.stale', jsonb_build_object('checkins', jsonb_build_array(NEW.id)),
                             NEW.stale_at);
    ELSE
        PERFORM ops.cancel_due('checkin.stale', jsonb_build_object('checkins', jsonb_build_array(NEW.id)));
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.state = 'running' AND NEW.state <> 'running' THEN
        PERFORM ops.ai_team_freed(NEW.team_id, OLD.stale_at);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS ai_checkin_due ON usr.ai_checkins;
CREATE TRIGGER ai_checkin_due
    AFTER INSERT OR UPDATE OF state, stale_at OR DELETE ON usr.ai_checkins
    FOR EACH ROW
    EXECUTE FUNCTION ops.ai_checkin_due();

-- What is pending, running or switched on now. A check-in running from before this has no stale
-- time: it gets the one the backend would have given it (AUTOPILOT_CHECKIN_TIMEOUT_SECONDS' 360 s and
-- the sweep's 10-minute margin). Every switched-on team is looked at once now, which writes its
-- real next look.
SELECT count(ops.emit_due('ask.due', jsonb_build_object('asks', jsonb_build_array(id)), due_at))
FROM usr.ai_asks
WHERE state = 'pending';

UPDATE usr.ai_checkins SET stale_at = started_at + interval '16 minutes'
WHERE state = 'running' AND stale_at IS NULL;

UPDATE usr.autopilot SET next_checkin_at = now()
WHERE paused_at IS NULL;
