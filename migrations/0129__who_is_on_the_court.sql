-- Migration 0129: who is on the court (the Backboard row `on-the-court`).
--
-- The league's live box score marks the five of each team who are on the court. nba.live_player_stats.on_court keeps
-- that mark, as of the last read, and only while a period is being played. The data platform writes it with the rest of
-- the line; a build of it from before this column leaves it false.

ALTER TABLE nba.live_player_stats ADD COLUMN IF NOT EXISTS on_court boolean NOT NULL DEFAULT false;
