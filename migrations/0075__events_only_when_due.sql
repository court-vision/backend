-- Migration 0075: the last no-op triggers go (the indirect-triggers sweep's third chunk).
--
-- James (2026-12-13): "there should be no concept of a no-op event". Three jobs were still started
-- for nothing most of the time:
--
-- - Dime's events took every news.stored and every verdict.reaction, and recorded nothing on 125 of
--   125 calls on 2026-12-17: the players were on no roster Dime runs. Dime reads each team's roster
--   from ESPN, so nothing at the write could tell. usr.autopilot_rosters now holds each team's players
--   as Dime last read them (services/ai/events.py writes it on every fresh read, at each check-in look
--   of a team that listens, and on every add or drop Court Vision sends that counts today), and two
--   kinds are recorded
--   only for players on the roster of a team that listens:
--     dime.news {items}               a news item of the kinds Dime reacts to (injury, availability,
--                                     lineup, transaction; services/ai/events.NEWS_KINDS), published in
--                                     the last three hours (NEWS_FRESH), naming such a player. From the
--                                     item's player links, written right after the item.
--     dime.verdicts {players, changes}  the changes of a verdict.reaction about such players.
--   A team listens while its usr.autopilot row is unpaused and still its owner's, and its Late
--   scratches row is at AI (the autopilot switch, or the row itself; services/ai/autonomy.at_ai).
--   Both triggers never abort the write they follow: an error in one is a warning, and the item or
--   the verdict.reaction lands without Dime's event.
-- - The news reader took every news.stored and asked nothing on 54 of 114 calls: the item was not of a
--   kind it reads. The news feed now records news.to_read itself, for the items the reader reads
--   (data-platform's pipelines/news_claims.py has the rule), so news.stored has no reader left and its
--   trigger goes.
-- - preseason-market and playoffs ran on daily clocks all year and did nothing outside their windows.
--   Each endpoint now sets its own next time (preseason_market.due, playoffs.due). Both are set due
--   now, once, here: the first look writes the real times.

CREATE TABLE IF NOT EXISTS usr.autopilot_rosters (
    team_id    integer                  NOT NULL REFERENCES usr.teams (team_id) ON DELETE CASCADE,
    player_id  integer                  NOT NULL,
    read_at    timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, player_id)
);

CREATE INDEX IF NOT EXISTS autopilot_rosters_player ON usr.autopilot_rosters (player_id);

COMMENT ON TABLE usr.autopilot_rosters IS
    'Each team''s players (NBA ids) as Dime last read them from ESPN (services/ai/events.py): what '
    'dime.news and dime.verdicts are recorded for (migration 0075).';

-- Whether a team Dime takes events on rosters the player, as Dime last read its roster.
CREATE OR REPLACE FUNCTION ops.dime_hears(p_player integer)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1
          FROM usr.autopilot_rosters r
          JOIN usr.autopilot a ON a.team_id = r.team_id
          JOIN usr.teams t ON t.team_id = a.team_id AND t.user_id = a.user_id
         WHERE r.player_id = p_player
           AND a.paused_at IS NULL
           AND (a.autopilot OR 'late_scratch' = ANY (a.ai_rows))
    )
$$;

-- Only the triggers below call it (as the migration's owner, SECURITY DEFINER): no other role
-- learns from it whether a player is on a stored roster.
REVOKE EXECUTE ON FUNCTION ops.dime_hears(integer) FROM PUBLIC;

-- nba.news_item_players: the news feed links an item to its players in the statement after the
-- item's own insert, so the item's kind and time are there to read.
CREATE OR REPLACE FUNCTION ops.news_item_players_stored()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    ids jsonb;
BEGIN
    SELECT jsonb_agg(DISTINCT i.id ORDER BY i.id) INTO ids
      FROM new_rows n
      JOIN nba.news_items i ON i.id = n.news_item_id
     WHERE i.kind IN ('injury', 'availability', 'lineup', 'transaction')
       AND i.published_at IS NOT NULL
       AND i.published_at >= now() - interval '3 hours'
       AND ops.dime_hears(n.player_id);
    IF ids IS NOT NULL THEN
        PERFORM ops.emit_event('dime.news', jsonb_build_object('items', ids));
    END IF;
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    -- Dime's event is a side effect: the news feed's links land without it
    RAISE WARNING USING MESSAGE = 'dime.news not recorded: ' || SQLERRM || ' (' || SQLSTATE || ')';
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS news_item_players_stored ON nba.news_item_players;
CREATE TRIGGER news_item_players_stored
    AFTER INSERT ON nba.news_item_players
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION ops.news_item_players_stored();

-- ops.events: a verdict.reaction (the availability run's, or a news claim's, recorded with
-- ops.emit_event) is Dime's for the changes about players it hears.
CREATE OR REPLACE FUNCTION ops.dime_verdicts()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    heard   jsonb;
    players jsonb;
BEGIN
    -- The cast sits inside its own guard (a CASE), since Postgres doesn't promise the order a WHERE's
    -- conditions run in: a change whose player_id isn't a small whole number is no one's
    WITH x AS (
        SELECT e.c, e.n,
               CASE WHEN jsonb_typeof(e.c) = 'object' AND (e.c ->> 'player_id') ~ '^[0-9]{1,9}$'
                    THEN (e.c ->> 'player_id')::integer END AS player_id
          FROM jsonb_array_elements(
                   CASE WHEN jsonb_typeof(NEW.keys -> 'changes') = 'array' THEN NEW.keys -> 'changes' ELSE '[]'::jsonb END
               ) WITH ORDINALITY AS e(c, n)
    )
    SELECT jsonb_agg(x.c ORDER BY x.n), jsonb_agg(DISTINCT x.player_id ORDER BY x.player_id)
      INTO heard, players
      FROM x
     WHERE x.player_id IS NOT NULL
       AND ops.dime_hears(x.player_id);
    IF heard IS NOT NULL THEN
        PERFORM ops.emit_event('dime.verdicts', jsonb_build_object('players', players, 'changes', heard));
    END IF;
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    -- Dime's event is a side effect: the availability run's verdict.reaction lands without it
    RAISE WARNING USING MESSAGE = 'dime.verdicts not recorded: ' || SQLERRM || ' (' || SQLSTATE || ')';
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS dime_verdicts ON ops.events;
CREATE TRIGGER dime_verdicts
    AFTER INSERT ON ops.events
    FOR EACH ROW
    WHEN (NEW.kind = 'verdict.reaction')
    EXECUTE FUNCTION ops.dime_verdicts();

-- news.stored: no job takes it any more (Dime's events take dime.news, the reader news.to_read).
DROP TRIGGER IF EXISTS news_items_stored ON nba.news_items;
DROP FUNCTION IF EXISTS ops.news_items_stored();

-- Every team that listens is looked at once now: the look reads its roster (and writes its next look).
UPDATE usr.autopilot SET next_checkin_at = now()
 WHERE paused_at IS NULL AND (autopilot OR 'late_scratch' = ANY (ai_rows));

-- The two calendar jobs' first look: each writes its own next time.
SELECT ops.emit_due('preseason_market.due', '{}'::jsonb, now());
SELECT ops.emit_due('playoffs.due', '{}'::jsonb, now());
