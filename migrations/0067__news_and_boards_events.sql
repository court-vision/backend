-- Migration 0067: the events of the trigger runner's step 2 (chains between services become routes).
--
-- Until now the data platform chained work onto its own writes: the news feed posted each tick's new
-- items to the backend (Dime's event check-ins) and started the news reader (Jev's claims), the
-- availability run posted its late scratches to the backend (Dime's events, the late-scratch swap),
-- and the morning build started the analyst. Each of those becomes a cron-runner job on an event
-- ("One trigger runner: cron-runner", step 2; migration 0066 has the bus):
--
-- - news.stored {items}: rows added to nba.news_items, by id. Dime's events and the news reader take
--   it. The links to players and teams are written in the same transaction, so they are there when
--   the event is read.
-- - boards.stored {dates, sources}: rows written to nba.daily_rankings (the morning's boards, ESPN's
--   ranks, the analyst's rebuilt and kept-beside boards). The analyst takes it; its own gate decides
--   whether a run is due, so a board it rebuilt itself starts nothing.
--
-- A third kind, verdict.reaction {players, dates, changes}, has no trigger: which verdict changes a
-- late scratch answers is the availability run's decision (out, doubtful or available, game not
-- tipped, and a verdict written the evening before counts on its game's own day), so the run
-- records the event itself with ops.emit_event, right after it writes the verdicts. It needs to
-- look the function up, hence USAGE on the schema for every role; the tables stay private.
--
-- ops.event_answers: an event job that acts once per item of an event (the late-scratch swap, one
-- verdict change at a time) claims each item before it acts (claimed_at) and marks it answered
-- after (answered_at), so an event sent to it twice (a retry after a timeout, a restart before
-- cron-runner marked it handled) does not swap or email twice. A claim never answered (the process
-- died mid-answer) is taken again after the job's lease (services/event_jobs.py). It goes with its
-- event when cron-runner deletes events past 14 days.

GRANT USAGE ON SCHEMA ops TO PUBLIC;

CREATE TABLE IF NOT EXISTS ops.event_answers (
    event_id     bigint                   NOT NULL REFERENCES ops.events (id) ON DELETE CASCADE,
    job          text                     NOT NULL,
    item         text                     NOT NULL,
    claimed_at   timestamp with time zone NOT NULL DEFAULT now(),
    answered_at  timestamp with time zone,
    PRIMARY KEY (event_id, job, item)
);

-- nba.news_items: the news feed stores each item once per (source, source item id); a repeat is
-- skipped by the insert itself, so only the rows really added are in new_rows.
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

-- nba.daily_rankings: a board is written in batches (and a forced rebuild replaces the day's rows),
-- so the keys are the day and the boards' sources; the same keys in one transaction are one event.
CREATE OR REPLACE FUNCTION ops.daily_rankings_stored()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    r record;
BEGIN
    SELECT jsonb_agg(DISTINCT n.as_of_date ORDER BY n.as_of_date) AS dates,
           jsonb_agg(DISTINCT n.source ORDER BY n.source)         AS sources
      INTO r
      FROM new_rows n;
    IF r.dates IS NOT NULL THEN
        PERFORM ops.emit_event('boards.stored', jsonb_build_object('dates', r.dates, 'sources', r.sources));
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS daily_rankings_inserted ON nba.daily_rankings;
CREATE TRIGGER daily_rankings_inserted
    AFTER INSERT ON nba.daily_rankings
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION ops.daily_rankings_stored();

DROP TRIGGER IF EXISTS daily_rankings_updated ON nba.daily_rankings;
CREATE TRIGGER daily_rankings_updated
    AFTER UPDATE ON nba.daily_rankings
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION ops.daily_rankings_stored();
