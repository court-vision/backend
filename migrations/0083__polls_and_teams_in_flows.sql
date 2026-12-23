-- Migration 0083: what the four polls, the late scratches and Dime's teams need as durable flows.
--
-- Durable flows on Restate (Backboard row restate-flows), step 5. The availability run, the news feed, the
-- player profiles and the schedule become Source objects of the flows service: a look at one runs its
-- pipeline and answers with everything that changed since the last look, and the flows tell whoever that
-- concerns (the engine, a late scratch's object, a team Dime runs). A look reads what changed from the
-- tables, so the tables have to say when:
--
-- nba.player_availability
--   moved_at  when the verdict or the expected return last moved: the pricing engine reads both. A date's
--             first row counts when it differs from the player's previous game's (none: available), by its
--             verdict or, for a player still out, by a return that is still ahead. (The trigger of 0066 goes
--             by the verdict alone there.)
--   news_at   when a verdict change was last news on the date of its own game: what a late scratch and
--             Dime's teams answer. Not the same as changed_at, which on a row the league's report wrote the
--             evening before keeps the time of the report; the first look on the date is when it is news.
--   Both are written by the data platform's availability run. NULL: nothing since this migration.
--
-- Late scratches are answered once per change and team, whichever road brings them (the old event job, or
-- the late scratch's flow), so the ledger of 0067 (ops.event_answers, keyed by the event) moves to tables
-- keyed by the change itself, in the backend's own schema:
--
-- usr.late_scratches       a verdict change being answered (claimed_at), or answered (answered_at).
-- usr.late_scratch_teams   each team's own answer to it: a later pass over the change skips the team.
-- What ops.event_answers holds is copied, so a change answered before this deploy isn't answered again.
--
-- usr.settings_saves  what each save of settings answered, stored with the save itself: a save is a step of a
-- flow now, which runs again when its answer is lost, and one run again must not undo a later one. A row is
-- a user's save by the time it was good until, and the user's next save removes those over an hour old.
--
-- usr.dime_teams_of_players(players)  the teams of Dime's that listen and roster one of them, with whom.
-- usr.dime_teams_of_news(items)       the same for news items, of the kinds and freshness Dime reacts to.
-- The rules of 0075's ops.dime_hears and its news trigger, for the data platform to ask of a look's
-- changes. They run as the caller. The triggers, and every kind of event, stay until the bus is deleted.

SET LOCAL lock_timeout = '5s';

ALTER TABLE nba.player_availability ADD COLUMN IF NOT EXISTS moved_at timestamp with time zone;
ALTER TABLE nba.player_availability ADD COLUMN IF NOT EXISTS news_at timestamp with time zone;

COMMENT ON COLUMN nba.player_availability.moved_at IS
    'When the verdict or the expected return last moved (the engine''s inputs); written by the availability run.';
COMMENT ON COLUMN nba.player_availability.news_at IS
    'When a verdict change was last news on the game''s own date (late scratches, Dime); written by the availability run.';

CREATE INDEX IF NOT EXISTS player_availability_moved_at
    ON nba.player_availability (moved_at) WHERE moved_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS player_availability_news_at
    ON nba.player_availability (news_at) WHERE news_at IS NOT NULL;

-- ---- the late scratches' ledger -------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS usr.late_scratches (
    player_id    integer                  NOT NULL,   -- nba.players.id
    game_date    date                     NOT NULL,
    changed_at   timestamp with time zone NOT NULL,   -- when the verdict changed: with the two above, which change
    verdict      varchar(12)              NOT NULL,
    claimed_at   timestamp with time zone,            -- being answered since (NULL: by no one)
    answered_at  timestamp with time zone,            -- every team is done with it
    tries        integer                  NOT NULL DEFAULT 0,   -- how many times it was claimed
    PRIMARY KEY (player_id, game_date, changed_at)
);

COMMENT ON TABLE usr.late_scratches IS
    'Verdict changes a late-scratch swap answers, each once (services/late_scratch_flow.py; migration 0083).';

CREATE TABLE IF NOT EXISTS usr.late_scratch_teams (
    player_id    integer                  NOT NULL,
    game_date    date                     NOT NULL,
    changed_at   timestamp with time zone NOT NULL,
    team_id      integer                  NOT NULL REFERENCES usr.teams (team_id) ON DELETE CASCADE,
    answered_at  timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, game_date, changed_at, team_id),
    FOREIGN KEY (player_id, game_date, changed_at)
        REFERENCES usr.late_scratches (player_id, game_date, changed_at) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS late_scratch_teams_team ON usr.late_scratch_teams (team_id);

COMMENT ON TABLE usr.late_scratch_teams IS
    'The teams that have had their answer to a verdict change: swapped, emailed, or nothing to do (migration 0083).';

-- The answers so far: 0067's items are "player:date", and "player:date:team:id" for a team's own. The change's
-- time is in its event, or is the event's own for a change without one, as services/event_jobs.py reads it. One
-- that can't be read is left out (a warning), never a failed deploy.
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT e.id AS event_id, c.change, COALESCE(NULLIF(c.change ->> 'changed_at', ''), e.at::text) AS changed_at
          FROM ops.events e
         CROSS JOIN LATERAL jsonb_array_elements(
                   CASE WHEN jsonb_typeof(e.keys -> 'changes') = 'array' THEN e.keys -> 'changes' ELSE '[]'::jsonb END
               ) AS c(change)
         WHERE e.kind = 'verdict.reaction'
           AND EXISTS (SELECT 1 FROM ops.event_answers a WHERE a.event_id = e.id AND a.job = 'late-scratch')
         ORDER BY e.id
    LOOP
        BEGIN
            INSERT INTO usr.late_scratches AS s
                   (player_id, game_date, changed_at, verdict, claimed_at, answered_at, tries)
            SELECT (r.change ->> 'player_id')::integer, (r.change ->> 'game_date')::date,
                   r.changed_at::timestamptz, r.change ->> 'verdict',
                   max(a.claimed_at) FILTER (WHERE a.item = x.item), max(a.answered_at) FILTER (WHERE a.item = x.item), 1
              FROM ops.event_answers a
             CROSS JOIN (SELECT (r.change ->> 'player_id') || ':' || (r.change ->> 'game_date') AS item) x
             WHERE a.event_id = r.event_id AND a.job = 'late-scratch'
               AND (a.item = x.item OR starts_with(a.item, x.item || ':team:'))
            HAVING count(*) > 0
            ON CONFLICT (player_id, game_date, changed_at) DO NOTHING;

            INSERT INTO usr.late_scratch_teams (player_id, game_date, changed_at, team_id, answered_at)
            SELECT (r.change ->> 'player_id')::integer, (r.change ->> 'game_date')::date,
                   r.changed_at::timestamptz, t.team_id, a.answered_at
              FROM ops.event_answers a
              JOIN usr.teams t
                ON a.item = (r.change ->> 'player_id') || ':' || (r.change ->> 'game_date') || ':team:' || t.team_id
             WHERE a.event_id = r.event_id AND a.job = 'late-scratch' AND a.answered_at IS NOT NULL
            ON CONFLICT DO NOTHING;
        EXCEPTION WHEN OTHERS THEN
            RAISE WARNING USING MESSAGE = 'a late scratch''s answer not copied: ' || SQLERRM || ' (' || SQLSTATE || ')';
        END;
    END LOOP;
END;
$$;

-- ---- a save of settings, once ---------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS usr.settings_saves (
    user_id     integer                  NOT NULL REFERENCES usr.users (user_id) ON DELETE CASCADE,
    good_until  timestamp with time zone NOT NULL,      -- which save: a time of its own, to the microsecond
    kind        text                     NOT NULL,
    answer      jsonb                    NOT NULL,
    saved_at    timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, good_until)
);

COMMENT ON TABLE usr.settings_saves IS
    'What each save of settings answered, kept an hour: one run again gives it (services/settings_flow.py; migration 0083).';

-- ---- whom Dime's teams hear about -----------------------------------------------------------------

-- A team listens while its usr.autopilot row is unpaused and still its owner's, and its Late scratches row
-- is at AI (the autopilot switch, or the row itself; services/ai/autonomy.at_ai). Its roster is the one Dime
-- last read (usr.autopilot_rosters, 0075).
CREATE OR REPLACE FUNCTION usr.dime_teams_of_players(players integer[])
RETURNS TABLE (team_id integer, player_id integer)
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT r.team_id, r.player_id
      FROM usr.autopilot_rosters r
      JOIN usr.autopilot a ON a.team_id = r.team_id
      JOIN usr.teams t ON t.team_id = a.team_id AND t.user_id = a.user_id
     WHERE r.player_id = ANY ($1)
       AND a.paused_at IS NULL
       AND (a.autopilot OR 'late_scratch' = ANY (a.ai_rows))
     ORDER BY 1, 2
$$;

-- The kinds and the hours are services/ai/events.py's NEWS_KINDS and NEWS_FRESH: change them together
-- (tests/unit/test_ai_events.py checks they agree).
CREATE OR REPLACE FUNCTION usr.dime_teams_of_news(items bigint[])
RETURNS TABLE (team_id integer, news_item_id bigint)
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
    WITH about AS (
        SELECT i.id, n.player_id
          FROM nba.news_items i
          JOIN nba.news_item_players n ON n.news_item_id = i.id
         WHERE i.id = ANY ($1)
           AND i.kind IN ('injury', 'availability', 'lineup', 'transaction')
           AND i.published_at IS NOT NULL
           AND i.published_at >= now() - interval '3 hours'
    )
    SELECT DISTINCT h.team_id, about.id
      FROM usr.dime_teams_of_players(ARRAY(SELECT DISTINCT player_id FROM about)) h
      JOIN about ON about.player_id = h.player_id
     ORDER BY 1, 2
$$;
