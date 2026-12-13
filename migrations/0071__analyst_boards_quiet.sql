-- Migration 0071: the analyst's own board writes record no event (the trigger runner's step 4c).
--
-- boards.stored (migration 0067) starts cron-runner's analyst job when the morning build
-- stores the day's boards. The analyst then stores boards of its own, built on the
-- projection with its notes: under `cv` once it is live (the source the morning build
-- writes too) and its second boards under `cv_plain` (`cv_shadow` while in shadow). Those
-- writes fired boards.stored as well, so each morning's analyst run started the analyst job
-- once more, for a call that found the run done and skipped.
--
-- The source can't tell the two writers apart, so the writer says who it is: the analyst
-- runs `SET LOCAL cv.board_writer = 'analyst'` in the transaction that stores its boards,
-- and the trigger records nothing for that transaction's writes. SET LOCAL ends with the
-- transaction, so a pooled connection carries nothing to its next user. Nothing reacts to
-- the analyst's rewrite today; one that should (a cache cleared by events, later) gets a
-- kind of its own then, not an event no job takes.

CREATE OR REPLACE FUNCTION ops.daily_rankings_stored()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    r record;
BEGIN
    IF current_setting('cv.board_writer', true) = 'analyst' THEN
        RETURN NULL;
    END IF;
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
