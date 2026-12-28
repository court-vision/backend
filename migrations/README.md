# Schema migrations

This directory is the **single source of truth for the shared PostgreSQL schema** —
`usr.*`, `nba.*`, `stats_s2.*`, and `ops.*` (the services' own operational data). The backend and data-platform services share one
database; data-platform reads and writes these tables but never alters schema. Any
schema change for either service lands here as a new migration.

Migrations are plain SQL run by [yoyo-migrations](https://ollycope.com/software/yoyo/).
They are applied automatically at backend startup (`db.migrate.apply_migrations`, called
from `init_db()`), so a deploy that ships a migration applies it before serving traffic.
A failing migration aborts startup — Railway keeps the previous deployment serving.

## Adding a migration

1. Create `NNNN__short_snake_description.sql` with the next four-digit number.
2. Write idempotent-where-possible SQL (`IF NOT EXISTS`, `DROP VIEW IF EXISTS` + `CREATE VIEW`).
3. Optionally add `NNNN__short_snake_description.rollback.sql`.
4. Keep the Peewee model in sync — models describe the schema, they do not create it. A table data-platform
   touches too has its model in cv-core (`cv_core/db/models/`; the cv-core README says in which order the
   pull requests merge), any other in `db/models/`.
5. Run it locally: `.venv/bin/yoyo apply --batch --database "$DATABASE_URL" ./migrations`
   (or just start the app — it applies pending migrations on boot).

Only the schema version table lives in `public` (`_yoyo_migration`, `_yoyo_log`,
`_yoyo_version`, `yoyo_lock`). Never point a second migration chain at this database.

## Notes

- `0001__baseline.sql` is a cleaned `pg_dump --schema-only` of production taken on
  2026-08-23 and is what fresh environments are built from. Databases that already had
  the schema (production, staging) were adopted by marking the chain as applied without
  executing it — see `_predates_migrations` in `db/migrate.py`.
- Views (e.g. `nba.rankings`) are kept out of the baseline and defined in their own
  migration so revisions are a new numbered file rather than an edit to the dump.
- A migration needing `CREATE INDEX CONCURRENTLY` must start with
  `-- transactional: false`. Nothing undoes one that is cut off halfway, and an index that was being built
  stays behind `INVALID`, which `IF NOT EXISTS` takes for done. So it sets `SET lock_timeout = 0` first
  (waiting for a lock holds nobody else up here), then runs
  `DROP INDEX CONCURRENTLY IF EXISTS`, then creates it.
- One that locks several tables both services write all day starts with `-- transactional: false` too: each
  statement then commits by itself, so it never holds one table while it waits for the next. When it gives up on
  a lock, the next start goes on from there, so every statement has to be safe to run again.
  `0095__delete_the_event_bus.sql` is the worked example.
- **A migration waits 5 s for a lock, then gives up** (`LOCK_TIMEOUT` in `db/migrate.py`). It runs while
  the previous build still serves, games included, and a statement that waits for a busy table makes
  every query after it wait too. The new build then doesn't start and Railway keeps the previous one:
  deploy again. Nothing of that migration is left behind, except by one that isn't transactional (above).
  `SET LOCAL lock_timeout` in the file overrides it. What the limit doesn't cover is how
  long a statement works once it has its lock, so a rewrite of a big table still wants a quiet hour.
- The event bus of 0066 to 0083 (`ops.events`, its triggers and functions) went in 0095.
  Its rollback puts back only what older builds of gofer and data-platform name; the test
  fixture `event_bus` uses it where a test rolls back a migration from the bus's days.
- Never roll back 0096 (nor 0094) past 0098. Their rollbacks delete points and totals because the old tables still
  had them; since 0098 those tables are gone, and the points are the only record.
- **Dropping a column takes two releases.** Both services write the `nba.*` tables
  from their own copy of the Peewee models, and only the backend applies
  migrations — at startup. A drop shipped alongside the code that stopped writing
  the column will meet the *other* service's previous image still writing it, and
  that pipeline run fails with `UndefinedColumn`. Ship the code first, confirm a
  clean run, then ship the drop. `0008__drop_player_season_stats_rank.sql` is the
  worked example.
