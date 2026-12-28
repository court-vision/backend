-- Migration 0092: nba.players.name_normalized without accents, as every lookup asks for it.
--
-- The column was the name in lower case with its accents kept ("nikola jokić"), while a Yahoo roster, ESPN's
-- ownership list and most other sources are looked up without them ("nikola jokic"). A player with an accent in
-- his name was never found by name: on a Yahoo team he had no price and no NBA id, and nobody had his ownership.
--
-- The column now holds what cv_core.transformers.normalize_name makes of the name, and every writer and lookup
-- uses that one function. This is the same folding in SQL: the letters taken apart, the accents dropped, lower
-- case. It is written out here because unaccent() folds more than the function does ("đ" to "d").
--
-- Only the rows that differ are written. data-platform has to be on cv-core 0.16.1 before this runs: its older
-- profile pipeline writes the accents back.

SET LOCAL lock_timeout = '5s';

UPDATE nba.players
   SET name_normalized = lower(btrim(regexp_replace(normalize(name, NFD), '[\u0300-\u036f]', '', 'g')))
 WHERE name_normalized <> lower(btrim(regexp_replace(normalize(name, NFD), '[\u0300-\u036f]', '', 'g')));
