-- Takes every point and total of the two metrics with it, those that came after the copy too. The two old tables still have them.
DELETE FROM ops.metric_points WHERE service = 'backend' AND metric IN ('api.request', 'browser.trip');
DELETE FROM ops.metric_days WHERE service = 'backend' AND metric IN ('api.request', 'browser.trip');
