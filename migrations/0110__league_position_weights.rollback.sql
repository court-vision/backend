-- Rollback 0110: the weights are read again with the league's settings if it comes back.

ALTER TABLE usr.leagues DROP COLUMN IF EXISTS position_weights;
