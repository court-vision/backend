-- Puts back 0066's batch trigger: a dispatched batch that finishes is `<category>.finished` again.

-- nba.pipeline_batches: a dispatched batch's row gets completed_at when its
-- pipelines are done (PipelineBatch.close in the data platform). Batches that
-- were skipped are written already complete and are not events.
CREATE OR REPLACE FUNCTION ops.pipeline_batches_finished()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT n.category,
               jsonb_agg(DISTINCT n.nba_date) AS dates,
               jsonb_agg(n.id::text)          AS batches
        FROM new_rows n
        JOIN old_rows o ON o.id = n.id
        WHERE o.completed_at IS NULL
          AND n.completed_at IS NOT NULL
          AND n.decision = 'dispatched'
        GROUP BY n.category
    LOOP
        PERFORM ops.emit_event(r.category || '.finished',
                               jsonb_build_object('dates', r.dates, 'batches', r.batches));
    END LOOP;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS pipeline_batches_finished ON nba.pipeline_batches;
CREATE TRIGGER pipeline_batches_finished
    AFTER UPDATE ON nba.pipeline_batches
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION ops.pipeline_batches_finished();
