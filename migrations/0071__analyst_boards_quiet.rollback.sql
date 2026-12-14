-- Back to migration 0067's function: every board write records boards.stored.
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
