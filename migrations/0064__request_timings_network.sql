-- Migration 0064: each request's outside HTTP calls split into phases on the wire.
--
-- `network` splits the part of each bucket that made an HTTP call (`parts`)
-- into phases, keyed "<bucket>.<phase>" so a new phase needs no migration:
-- {"espn.connect": 12.1, "espn.tls": 30.4, "espn.send": 0.2, "espn.reply": 140.8,
-- "espn.receive": 18.0, "espn.other": 1.2}. A bucket's phases add up to its
-- part (core/request_timing.py, core/http_phases.py). `new_connections` counts
-- the connections each bucket opened: {"espn": 1}.
--
-- Nullable with no default: rows from before this migration read NULL, so the
-- Latency page can average phases over the requests that had them recorded.
-- Adding a nullable column rewrites nothing.

ALTER TABLE ops.request_timings
    ADD COLUMN IF NOT EXISTS network jsonb,
    ADD COLUMN IF NOT EXISTS new_connections jsonb;
