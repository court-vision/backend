-- Takes every point, total and alert with it.
DROP FUNCTION IF EXISTS ops.metric_points_day(date);
DROP TABLE IF EXISTS ops.alerts;
DROP TABLE IF EXISTS ops.metric_days;
DROP TABLE IF EXISTS ops.metric_points;
DROP TABLE IF EXISTS ops.metrics;
