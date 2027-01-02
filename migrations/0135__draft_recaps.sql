-- Migration 0135: a draft's recap, kept as it was graded (the Backboard row `baseball`).
--
-- A recap prices a room's picks. Basketball keeps its preseason projections by day, so its rooms are graded again on every
-- read. Another sport's seasons are priced by the features service as things stand now, and by June that says who had a good
-- spring and not who drafted well. So the first recap of a finished room is kept, and it is what the room shows from then on.
--
-- `graded_as` is what was graded: the picks, the room's shape and its scoring. A room whose picks are corrected afterwards, or
-- that is shown in another format, is graded for that, beside the one that is here.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS usr.draft_recaps (
    session_id    integer                     NOT NULL REFERENCES usr.draft_sessions (id) ON DELETE CASCADE,
    graded_as     char(64)                    NOT NULL,       -- sha-256
    day           date                        NOT NULL,       -- the day whose prices graded it
    recap         jsonb                       NOT NULL,       -- as the page reads it
    created_at    timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, graded_as)
);
