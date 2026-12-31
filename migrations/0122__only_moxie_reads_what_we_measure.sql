-- Migration 0122: only moxie reads what our services measure (the Backboard row "moxie answers for the ops page").
--
-- What stands in `ops` is moxie's: what is measured, its points, their daily totals and the alerts. The ops page asks moxie
-- for all of it since data-platform#208, so no other service's code names these tables. This has Postgres refuse them, so
-- that it stays so. A point goes to moxie, and so does a question.
--
-- moxie signs in as metrics_writer, with rights of its own (0089), and the login that runs the migrations owns the tables:
-- nothing changes for either.

REVOKE ALL ON ALL TABLES IN SCHEMA ops FROM backend, data_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops FROM backend, data_platform;
-- The next day's table of points too, and any other that is made in there
ALTER DEFAULT PRIVILEGES IN SCHEMA ops REVOKE SELECT ON TABLES FROM backend, data_platform;

-- Everybody could come in since 0067, to leave an event for the bus that 0095 took away. Now it is moxie, and the data
-- platform for ops.machine_file (0105), which says how much the database's own machine takes.
REVOKE USAGE ON SCHEMA ops FROM PUBLIC, backend;
