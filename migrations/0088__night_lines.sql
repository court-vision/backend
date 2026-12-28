-- Migration 0088: nba.night_lines, every player's projected and actual line for a night, whole, and the
-- steps the projection was built in (the Backboard row "Pricing model that tests and tunes itself").
--
-- nba.model_scores keeps how far off a night's lines were, as sums, and of each player only his points and
-- minutes. The dashboard's Model page now shows projected against actual for any stat, down to the player,
-- and what each part of the model did to a projection: his usual line, his last few games, teammates out,
-- the opponent, and so on. This is where it reads a player's from. The night's own sums stay in
-- nba.model_scores, which gets the steps' beside them.
--
-- A line here is a list of figures in one fixed order: fantasy points (standard scoring), minutes, pts, reb,
-- ast, stl, blk, tov, fgm, fga, fg3m, fg3a, ftm, fta. It is what he does if he plays; `chance` is that he does.
-- `steps` is a list of such lines, one after each step, in the order of the night's nba.model_scores.steps.
-- The last of them can differ from `projected`: a night whose morning was not kept (before 2026-12-24) is
-- worked out again on a later model, without the news of that day.
--
-- About 250 rows a night, 600 bytes each. data-platform's `model_score` pipeline writes them with the
-- night's score, for the projection of the night's own morning, and replaces them while the NBA still
-- corrects its box scores. Every row can be made again from nba.player_projections, nba.morning_inputs and
-- nba.player_game_stats, and nothing but the page reads them.

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS nba.night_lines (
    game_date   date                        NOT NULL,
    player_id   integer                     NOT NULL,
    season      varchar(7)                  NOT NULL,
    team        varchar(8)                  NOT NULL,       -- as he was projected that morning
    chance      real                        NOT NULL,       -- that he plays
    projected   real[]                      NOT NULL,
    actual      real[],                                     -- null: he did not play
    steps       real[],                                     -- null: not known for him that night
    updated_at  timestamp with time zone    NOT NULL DEFAULT now(),
    PRIMARY KEY (game_date, player_id)
);

-- A player's season
CREATE INDEX IF NOT EXISTS night_lines_player ON nba.night_lines (player_id, game_date);

-- {steps: [name, ...], said: [[...], ...], squared: [[...], ...]}: the lines after each step and the squares
-- of the misses left, summed over the players who played, in the order of figures above
ALTER TABLE nba.model_scores ADD COLUMN IF NOT EXISTS steps jsonb;
