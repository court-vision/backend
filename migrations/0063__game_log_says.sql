-- Migration 0063: a game line that follows the box score where the game log differs.
--
-- nba.player_game_stats is read from the NBA's game log (PlayerGameLogs), and
-- since data-platform#83 every stored line is held to that log each night.
-- The quality page audit (2026-12-04 to 2026-12-08) found the log itself a
-- turnover short on two games (Ty Jerome, LAL @ MEM 2026-11-29: the log has 2
-- where the NBA's own season totals, ESPN's box score and Basketball
-- Reference's have 3; Walter Clayton Jr., ORL @ DAL 2026-12-02: 1 against 2).
-- James (2026-12-08): fix the line from the box score.
--
-- The data platform rewrites such a stat from the game's box score when the
-- box score sides with the season totals, and this column is its note of what
-- the game log says instead: {"tov": 2} on a line whose tov is now the box
-- score's 3. The nightly comparison with the log reads it, so the line is not
-- put back while the log still says 2, and is the log's again once the log
-- moves. NULL on every line that is the game log's throughout, which is
-- nearly all of them.

ALTER TABLE nba.player_game_stats ADD COLUMN IF NOT EXISTS game_log_says jsonb;
