# Schema migrations

This directory is the **single source of truth for the shared PostgreSQL schema**. The backend and data-platform services
share one database; data-platform reads and writes these tables but never alters schema. Any schema change for either service
lands here as a new migration.

## Who writes what

The schema's name says it, and Postgres refuses the rest (`0102__a_schema_has_one_writer.sql`):

| Schema | What is in it | Who writes it |
|---|---|---|
| `nba` | the NBA's facts, and what we make of them | data-platform |
| `nfl` | the NFL's facts | data-platform |
| `mlb` | baseball's facts | data-platform |
| `league` | facts about fantasy leagues, as ESPN and Yahoo say them | data-platform |
| `usr` | people, their teams, and what was done for them | backend (and gofer's notifier drops a device that is gone) |
| `ops` | what we measure | moxie, with a login of its own |

- The backend and data-platform read the first five. The features engine reads each sport's (`nba`, `nfl`, `mlb`), and nothing else.
- Only moxie reads `ops` (0122). Whoever wants to know what was measured asks moxie, as the ops page does.
- Each of the three has a role of its name, and takes it as its connection opens (`-c role=backend`; cv-core's
  `service_role.py`). Nobody signs in with one, so there is no password to keep. The migrations run as the login itself, which
  owns the tables.
- A new table needs no grant: what may be done to it comes with its schema. So put it in the schema of the service that writes
  it. A new schema needs its `GRANT`s and its `ALTER DEFAULT PRIVILEGES`. A new sport: copy 0115's last seven lines.
- What still crosses the line is listed in 0102, each with what ends it. A new exception is a `GRANT` in a migration that says
  why, so it is seen in a review. First ask the service that owns the table to do it.
- What only the owner or a superuser may do is a function that does just that, and one service may call it: the rankings'
  refresh (`nba.refresh_rankings`), and the files that say what the database's machine takes (`ops.machine_file`).
- In the integration tests a service's own code runs in its role, and what the test itself sends runs as the owner. A
  `permission denied for table …` there is the boundary, not the test.
- The roles belong to the database server, and a dump leaves them out: before one is restored on another server, run
  `CREATE ROLE backend NOLOGIN; CREATE ROLE data_platform NOLOGIN; CREATE ROLE features NOLOGIN;`.
- `stats_s2` is left from before 0102. No service reads or writes it, but the Developer desk's query tool may read it: look
  there before you drop it.

A pull request that changes a migration also runs the database tests of data-platform, features and gofer's notifier on the
tables it makes, with the code on their `main` (`.github/workflows/readers.yml`). Red there means that a service in production
would break, so its change goes first.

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

A service that isn't written in Python makes its test database with `make_database.sh <url>`: every migration, with nothing but
psql. gofer's and features' CI do.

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
  a lock, yoyo undoes the statements before it, and pairs them with the rollback file's by counting from that file's end:
  write the rollback as the mirror of the migration, one statement for one, or leave it out. A start that is killed undoes
  nothing and the next one goes on from there, so every statement has to be safe to run again.
  `0102__a_schema_has_one_writer.sql` is the worked example.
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
