-- Migration 0110: a league may pay one position differently for a stat (Backboard row `other-sports`).
--
-- Football does: a sack is worth a point to a defense and nothing to anyone else, and many leagues pay a
-- tight end more for a catch. `point_weights` stays what everybody is paid; this holds, by position, the
-- stats it is paid otherwise for: {"D/ST": {"def_sack": 1.0}, "TE": {"rec": 1.5}}. Basketball's is empty.

SET LOCAL lock_timeout = '5s';

ALTER TABLE usr.leagues
    ADD COLUMN IF NOT EXISTS position_weights jsonb NOT NULL DEFAULT '{}'::jsonb;
