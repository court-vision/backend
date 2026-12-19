-- Takes out 0075: Dime's two kinds and their roster table go, and every stored news item records
-- news.stored again (0067's trigger, as 0067 wrote it). The preseason_market.due and playoffs.due
-- events already on the bus stay (a cron-runner with the old daily clocks does not read them).

DROP TRIGGER IF EXISTS dime_verdicts ON ops.events;
DROP FUNCTION IF EXISTS ops.dime_verdicts();
DROP TRIGGER IF EXISTS news_item_players_stored ON nba.news_item_players;
DROP FUNCTION IF EXISTS ops.news_item_players_stored();
DROP FUNCTION IF EXISTS ops.dime_hears(integer);
DROP TABLE IF EXISTS usr.autopilot_rosters;

CREATE OR REPLACE FUNCTION ops.news_items_stored()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    ids jsonb;
BEGIN
    SELECT jsonb_agg(n.id ORDER BY n.id) INTO ids FROM new_rows n;
    IF ids IS NOT NULL THEN
        PERFORM ops.emit_event('news.stored', jsonb_build_object('items', ids));
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS news_items_stored ON nba.news_items;
CREATE TRIGGER news_items_stored
    AFTER INSERT ON nba.news_items
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION ops.news_items_stored();
