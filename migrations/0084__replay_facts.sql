-- Migration 0084: what a replay of the pricing model needs and nothing kept (the Backboard row
-- "Pricing model that tests and tunes itself", step 2).
--
-- A replay prices a past morning again, with other weights or other code, and scores it against
-- what happened. Box scores, games and player history are all stored already. Two things were not:
--
--   nba.morning_inputs       everything the pricing engine read for a morning, as it read it. The
--                            verdicts, the profiles (who is on which team), the schedule and the
--                            notes are overwritten as the season goes on, and the NBA corrects box
--                            scores for days, so a morning could not be built again. One row a
--                            morning, written in the same transaction as the rows it was built
--                            into (nba.player_projections, source cv_live) and replaced with them:
--                            `pipeline_run_id` is theirs. `inputs` is the engine's own document
--                            (features `engine/src/replay/saved.rs`), 0.4 MB in December and 1 MB in April, compressed;
--                            nothing here or in data-platform reads inside it.
--   nba.injury_reports /     the NBA's official injury report as it stood at 5:30 PM ET, one a day,
--   nba.injury_report_lines  back to October 2019: before November 2026 nothing stored who was
--                            listed as what. A report covers that night's games and the next
--                            day's, so the line with report_day = game_date is what was known at
--                            lineup time, and the one a day earlier what a morning knew.
--
-- The old reports are apart from nba.availability_reports on purpose. That one is the live log
-- (what each source said, as it changed), and the verdicts, the lineup reactions and the status
-- fit read it. Nothing live reads these.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS nba.morning_inputs (
    season           varchar(7)               NOT NULL,
    as_of_date       date                     NOT NULL,
    notes            varchar(8)               NOT NULL,     -- whose notes the stored rows read
    inputs           jsonb                    NOT NULL,
    pipeline_run_id  uuid,
    created_at       timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (season, as_of_date),
    CONSTRAINT morning_inputs_notes CHECK (notes IN ('hand', 'analyst'))
);

CREATE TABLE IF NOT EXISTS nba.injury_reports (
    report_day   date                     PRIMARY KEY,      -- the Eastern day it was published
    state        varchar(8)               NOT NULL,         -- read | missing (none published) | unread (another layout)
    issued_at    timestamp with time zone,                  -- the report's own stamp
    not_filed    jsonb                    NOT NULL DEFAULT '[]'::jsonb,     -- [[game date, team], ...]
    unread_rows  integer                  NOT NULL DEFAULT 0,               -- rows that made no sense
    created_at   timestamp with time zone NOT NULL DEFAULT now(),
    CONSTRAINT injury_reports_state CHECK (state IN ('read', 'missing', 'unread'))
);

CREATE TABLE IF NOT EXISTS nba.injury_report_lines (
    report_day  date          NOT NULL REFERENCES nba.injury_reports (report_day) ON DELETE CASCADE,
    game_date   date          NOT NULL,
    team        varchar(3)    NOT NULL,
    listed_as   varchar(100)  NOT NULL,     -- "Wembanyama, Victor"
    player_id   integer,                    -- NULL: nobody we know by that name (no key: like player_history)
    status      varchar(12)   NOT NULL
                CHECK (status IN ('out', 'doubtful', 'questionable', 'probable', 'available')),
    reason      text,                       -- "Injury/Illness - Right Ankle; Sprain"
    PRIMARY KEY (report_day, game_date, team, listed_as)
);

CREATE INDEX IF NOT EXISTS injury_report_lines_game ON nba.injury_report_lines (game_date, player_id);
