-- Runs that wait for a person cannot be told in the older schema: they end.
UPDATE runs
SET status = 'cancelled', ended_at = now(), holder = NULL, held_until = NULL
WHERE create_ticket AND ended_at IS NULL;
DROP INDEX ix_runs_open;
ALTER TABLE runs
    DROP CONSTRAINT ck_runs_created,
    DROP CONSTRAINT ck_runs_decision,
    DROP CONSTRAINT ck_runs_waiting,
    DROP CONSTRAINT ck_runs_ticket,
    DROP CONSTRAINT ck_runs_status;
UPDATE runs SET ticket = NULL WHERE status <> 'succeeded';
ALTER TABLE runs
    DROP COLUMN create_ticket,
    DROP COLUMN decide_by,
    DROP COLUMN decision,
    DROP COLUMN decided_by,
    DROP COLUMN decided_by_email,
    DROP COLUMN decided_at,
    DROP COLUMN ticket_url,
    ADD CONSTRAINT ck_runs_status CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    ADD CONSTRAINT ck_runs_ticket CHECK ((status = 'succeeded') = (ticket IS NOT NULL));
CREATE INDEX ix_runs_open ON runs (created_at) WHERE status IN ('queued', 'running');
