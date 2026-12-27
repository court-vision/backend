-- Takes every point and total of the data checks with it, those that came after the copy too. The two old tables still have them.
DELETE FROM ops.metric_points WHERE service = 'data-platform' AND metric = 'quality.check';
DELETE FROM ops.metric_days WHERE service = 'data-platform' AND metric = 'quality.check';
