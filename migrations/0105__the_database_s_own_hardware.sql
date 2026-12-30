-- The data platform measures how much memory and processor Postgres's container takes, and reads that in files on the
-- database's machine. Only a superuser may read a file there, or a role that may then read every file, the tables' own
-- included. So the database reads for it, and only the files that say this.
CREATE OR REPLACE FUNCTION ops.machine_file(path text) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF path <> '/proc/meminfo' AND path !~ '^/sys/fs/cgroup/[a-z.]+$' THEN
        RAISE insufficient_privilege USING MESSAGE = format('%s is none of the files that say what the machine is taking', path);
    END IF;
    RETURN pg_read_file(path, true);        -- none where there is no such file
END $$;
REVOKE ALL ON FUNCTION ops.machine_file(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops.machine_file(text) TO data_platform;
