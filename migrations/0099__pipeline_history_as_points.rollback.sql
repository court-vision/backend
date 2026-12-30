-- Takes back the runs that were copied: those before the first point that data-platform sent itself, which has another id.
-- What its own points were given stays (nothing reads it but the dashboard), and so do the daily totals: the table has the same.
DELETE FROM ops.metric_points AS point
USING nba.pipeline_runs AS row
WHERE point.service = 'data-platform' AND point.metric = 'pipeline.run' AND point.id = md5('pipeline.run ' || row.id)::uuid;
