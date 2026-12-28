-- Migration 0103: how much memory and processor the database takes (the Backboard row "CPU and memory of every service in our
-- metrics").
--
-- Every service reads that itself, from the files that Linux keeps about its container. Nothing of ours runs in the database's
-- container but the database, so it reads them for the metrics proxy. Only a superuser may read a file of the server, so this
-- does it with the owner's rights, and it takes no argument: these three files and no other. One that isn't there is null.

CREATE OR REPLACE FUNCTION ops.hardware_files() RETURNS TABLE (path text, contents text)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog
AS $$
    SELECT file, pg_read_file(file, true)
    FROM unnest(ARRAY['/sys/fs/cgroup/memory.current', '/sys/fs/cgroup/cpu.stat', '/proc/meminfo']) AS file
$$;

REVOKE ALL ON FUNCTION ops.hardware_files() FROM PUBLIC;

-- ops/roles.sql makes the role, and repeats this for a database that was migrated first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'metrics_writer') THEN
        GRANT EXECUTE ON FUNCTION ops.hardware_files() TO metrics_writer;
    END IF;
END
$$;
