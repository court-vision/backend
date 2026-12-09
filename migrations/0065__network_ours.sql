-- Migration 0065: time on our own wire, and the browser's half of each request.
--
-- `wire` is the part of each of our own pieces' share of `parts` that the data
-- spent in transit: {"postgres": 4.1, "redis": 1.0, "features": 6.2}
-- (core/request_timing.py). Postgres and Redis are estimated from a measured
-- round trip per query or command; our services from the time they report
-- for their own work. A share of `parts`, never added to it.
--
-- `request_key` is the request's server span id, which the api sends the
-- browser in its Server-Timing header. The browser sends its own timing of
-- the call back with that key (POST /v1/timings/browser) into
-- ops.browser_timings: the trip there and back, which no server sees.
--
-- Nullable, no default: older rows read NULL, so the Latency page averages
-- wire over the requests that recorded it.

ALTER TABLE ops.request_timings
    ADD COLUMN IF NOT EXISTS wire jsonb,
    ADD COLUMN IF NOT EXISTS request_key text;

CREATE TABLE IF NOT EXISTS ops.browser_timings (
    request_key text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    -- DNS, TCP and TLS for a new connection; 0 on a reused one.
    setup_ms real NOT NULL,
    -- From the request leaving the browser to the last byte of the reply, less the
    -- api's own time: the trip both ways through Railway's edge.
    transit_ms real NOT NULL,
    -- From the fetch starting to the request leaving, less setup: the browser's
    -- own queue and any CORS preflight.
    queued_ms real NOT NULL,
    -- The protocol the call went over: "h2", "h3", "http/1.1".
    protocol text
);

CREATE INDEX IF NOT EXISTS browser_timings_received_at_idx ON ops.browser_timings (received_at);
