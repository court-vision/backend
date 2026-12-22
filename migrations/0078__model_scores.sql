-- Migration 0078: nba.model_scores, how the pricing model's stored lines did, a night at a time
-- (the Backboard row "Pricing model that tests and tunes itself", step 1).
--
-- Every morning of the season data-platform stores each player's live projection
-- (nba.player_projections, source 'cv_live'), and that row prices any day he has left. Once a
-- night's box scores are in, the morning run (pipeline `model_score`, after the day's boards)
-- sends those rows with what each player did to the pricing engine (features, POST
-- /v1/morning/score) and stores the answer here.
--
-- One row per night and `days_ahead`: 0 judges the night on its own morning's lines, 7 and 28 on
-- the lines stored a week and four weeks before it. `score` is sums, never averages, so any
-- stretch of nights is read by adding rows up: the misses in points, minutes and each stat, his
-- season's average scored beside them, the chance to play in bins, and the same by group (the
-- engine's `scorecard` module names each). `nights` is what was said and what happened player by
-- player, kept for `days_ahead` 0 alone.
--
-- A night is scored again for a few days after it, while the NBA still corrects box scores; the
-- row is replaced. Read by the dashboard's Model page alone: no price depends on it, and every
-- row can be made again from nba.player_projections and nba.player_game_stats.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS nba.model_scores (
    game_date       date         NOT NULL,      -- the night judged
    days_ahead      smallint     NOT NULL,      -- how many days before it the lines were stored
    season          varchar(7)   NOT NULL,
    version         text         NOT NULL,      -- what the lines were built with (raw.version)
    players         integer      NOT NULL,      -- projected players whose team played
    played          integer      NOT NULL,      -- of those, how many did
    score           jsonb        NOT NULL,
    nights          jsonb,
    updated_at      timestamp with time zone NOT NULL DEFAULT now(),
    pipeline_run_id uuid,
    PRIMARY KEY (game_date, days_ahead),
    CONSTRAINT model_scores_days_ahead CHECK (days_ahead >= 0)
);

CREATE INDEX IF NOT EXISTS model_scores_season ON nba.model_scores (season, days_ahead, game_date);
