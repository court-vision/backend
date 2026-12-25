-- Migration 0087: what the decision graph would have done at each of Dime's check-ins.
--
-- A check-in is Claude reading a board and making a handful of calls. The graph (services/ai/checkin_graph.py,
-- the Backboard row `dime-checkin-forks`) works the same calls out from the same stored board with rules, and
-- with Jev, a small decision model, where the numbers are close. It runs beside the check-ins and changes
-- nothing; a row here is one check-in under one version of the rules, so later rules can be held against the
-- same check-ins.
--
--   forks    each call: the move, who settled it (code or jev), the pick (change, hold, or claude where the
--            graph would have asked) and how it compares with what the check-in did
--   calls    what the check-in changed, as the ids it moved
--   missed   what it changed that no fork is about
--   same, differs, asked   the forks counted by result
--   model, input_tokens, cost_micros   Jev's request: no model and a cost of 0 when none was made, and
--            no cost when its answer didn't say what it cost

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS usr.ai_checkin_graphs (
    checkin_id    bigint                   NOT NULL REFERENCES usr.ai_checkins (id) ON DELETE CASCADE,
    version       smallint                 NOT NULL,
    created_at    timestamp with time zone NOT NULL DEFAULT now(),
    forks         jsonb                    NOT NULL,
    calls         jsonb                    NOT NULL,
    missed        jsonb                    NOT NULL,
    same          smallint                 NOT NULL,
    differs       smallint                 NOT NULL,
    asked         smallint                 NOT NULL,
    model         text,
    input_tokens  integer                  NOT NULL DEFAULT 0,
    cost_micros   bigint,
    PRIMARY KEY (checkin_id, version)
);
