-- Migration 0131: what the old app left goes (the Backboard row `boundary-checks`).
--
-- No code reads or writes either of these, and James chose on 2027-01-01 to delete them. That can't be undone, so the
-- rollback file puts back only the empty schema, which the rollbacks of 0102 and 0103 name. He kept `usr.lineups`, the
-- lineups that users saved from the old generator, which no code uses either.
--
--   usr.account_automation_0049     the accounts' automation from before 0049, kept for its rollback
--   stats_s2                        players' lines of 2025-26 from before the `nba` tables, which were filled from them
--
-- `stats_s2` goes only if `nba` has each of its lines. If one is missing, or something still hangs on its tables, it stays,
-- the rest of this migration goes in all the same, and the Postgres log says why.

DROP TABLE IF EXISTS usr.account_automation_0049;

DO $$
DECLARE games bigint; seasons bigint;
BEGIN
    SELECT count(*) INTO games FROM stats_s2.daily_player_stats old
    WHERE NOT EXISTS (SELECT FROM nba.player_game_stats kept WHERE kept.player_id = old.id AND kept.game_date = old.date);
    SELECT count(*) INTO seasons FROM stats_s2.cumulative_player_stats old
    WHERE NOT EXISTS (SELECT FROM nba.player_season_stats kept
                      WHERE kept.player_id = old.id AND kept.as_of_date = old.date);
    IF games + seasons > 0 THEN
        RAISE WARNING '0131: stats_s2 stays, nba lacks % of its game lines and % of its season lines', games, seasons;
        RETURN;
    END IF;
    DROP VIEW stats_s2.standings;
    DROP TABLE stats_s2.cumulative_player_stats, stats_s2.daily_player_stats;
    DROP SCHEMA stats_s2;
    RAISE LOG '0131: stats_s2 went, nba has every line of it';
EXCEPTION WHEN undefined_table OR invalid_schema_name OR dependent_objects_still_exist THEN
    RAISE WARNING '0131: stats_s2 stays: %', SQLERRM;
END $$;
