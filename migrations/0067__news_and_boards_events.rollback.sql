DROP TRIGGER IF EXISTS daily_rankings_updated ON nba.daily_rankings;
DROP TRIGGER IF EXISTS daily_rankings_inserted ON nba.daily_rankings;
DROP FUNCTION IF EXISTS ops.daily_rankings_stored();
DROP TRIGGER IF EXISTS news_items_stored ON nba.news_items;
DROP FUNCTION IF EXISTS ops.news_items_stored();
DROP TABLE IF EXISTS ops.event_answers;
REVOKE USAGE ON SCHEMA ops FROM PUBLIC;
