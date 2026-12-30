-- A ticket may be created in the ticket system, but only once a person has
-- approved it. The rules stand here too, so that no fault in the code can
-- record a created ticket nobody approved.
ALTER TABLE runs
    ADD COLUMN create_ticket    boolean NOT NULL DEFAULT false, -- the team asked for it
    ADD COLUMN decide_by        timestamptz,                    -- when waiting for a decision ends
    ADD COLUMN decision         text,
    ADD COLUMN decided_by       uuid,                           -- team-manager's ID of the person
    ADD COLUMN decided_by_email text,                           -- names them even after they are removed
    ADD COLUMN decided_at       timestamptz,
    ADD COLUMN ticket_url       text,                           -- where the ticket system says it is
    DROP CONSTRAINT ck_runs_status,
    DROP CONSTRAINT ck_runs_ticket,
    ADD CONSTRAINT ck_runs_status CHECK (
        status IN ('queued', 'running', 'waiting_approval', 'succeeded', 'failed', 'cancelled')),
    ADD CONSTRAINT ck_runs_ticket CHECK (
        CASE WHEN status IN ('waiting_approval', 'succeeded') THEN ticket IS NOT NULL
             ELSE ticket IS NULL OR create_ticket END),
    ADD CONSTRAINT ck_runs_waiting CHECK (
        status <> 'waiting_approval' OR (create_ticket AND decide_by IS NOT NULL AND decision IS NULL)),
    ADD CONSTRAINT ck_runs_decision CHECK (
        decision IN ('approved', 'rejected') AND num_nulls(ticket, decided_by, decided_by_email, decided_at) = 0
        OR num_nonnulls(decision, decided_by, decided_by_email, decided_at) = 0),
    ADD CONSTRAINT ck_runs_created CHECK (
        CASE WHEN status = 'succeeded' AND create_ticket THEN decision IS NOT DISTINCT FROM 'approved'
             ELSE ticket_url IS NULL END);

DROP INDEX ix_runs_open;
-- The queue, what waits for a person, and a team's open runs.
CREATE INDEX ix_runs_open ON runs (created_at) WHERE status IN ('queued', 'running', 'waiting_approval');
