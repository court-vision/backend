-- Rollback 0128: every scheduled pickup takes an open spot or joins the bench again.

ALTER TABLE usr.scheduled_pickups DROP COLUMN IF EXISTS start_over_idle;
