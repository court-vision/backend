-- The names with their accents again, as they were written before.
UPDATE nba.players SET name_normalized = lower(btrim(name)) WHERE name_normalized <> lower(btrim(name));
