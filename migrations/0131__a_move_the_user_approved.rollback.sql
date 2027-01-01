SET LOCAL lock_timeout = '5s';

UPDATE usr.autopilot_actions SET capability = CASE WHEN kind = 'lineup' THEN 'lineup' ELSE 'daily_actions' END
 WHERE capability = 'ask';
ALTER TABLE usr.autopilot_actions DROP CONSTRAINT IF EXISTS autopilot_actions_capability_check;
ALTER TABLE usr.autopilot_actions ADD CONSTRAINT autopilot_actions_capability_check
    CHECK (capability IN ('lineup', 'daily_actions', 'lanes', 'late_scratch'));

ALTER TABLE usr.ai_asks DROP CONSTRAINT IF EXISTS ai_asks_approval_check;
ALTER TABLE usr.ai_asks DROP COLUMN IF EXISTS approved_at;
ALTER TABLE usr.ai_asks DROP COLUMN IF EXISTS move;
