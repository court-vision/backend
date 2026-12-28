-- Puts the table back, empty, for the build of data-platform from before step 3, which writes a row for each run and can't
-- take gofer's reports without it. The rows are gone. Their points and daily totals stay: the ones that data-platform sent
-- itself carry the same service and metric.

CREATE TABLE nba.cron_job_runs (
    id uuid NOT NULL,
    job_name character varying(50) NOT NULL,
    triggered_at timestamp without time zone NOT NULL,
    completed_at timestamp without time zone NOT NULL,
    duration_ms integer NOT NULL,
    result character varying(20) NOT NULL,
    http_status integer,
    attempts integer NOT NULL,
    error_message text,
    response_snippet text
);

ALTER TABLE ONLY nba.cron_job_runs ADD CONSTRAINT cron_job_runs_pkey PRIMARY KEY (id);
CREATE INDEX cronjobrun_job_name ON nba.cron_job_runs USING btree (job_name);
CREATE INDEX cronjobrun_result ON nba.cron_job_runs USING btree (result);
CREATE INDEX cronjobrun_triggered_at ON nba.cron_job_runs USING btree (triggered_at);
