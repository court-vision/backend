-- Rollback 0133: ESPN keeps no old list, so what was said on each day is lost.

DROP TABLE IF EXISTS mlb.draft_market;
