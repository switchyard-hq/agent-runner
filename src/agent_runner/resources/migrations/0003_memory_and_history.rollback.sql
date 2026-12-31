DROP INDEX ix_runs_team;
DROP INDEX ix_runs_created;
ALTER TABLE runs
    DROP CONSTRAINT ck_runs_decision,
    DROP CONSTRAINT ck_runs_ticket,
    DROP CONSTRAINT ck_runs_deleted;
-- The older schema wants these runs to have a ticket: they get an empty one.
UPDATE runs SET ticket = '{"title": "deleted", "body": "", "sources": []}'
WHERE deleted_at IS NOT NULL AND (status = 'succeeded' OR decision IS NOT NULL);
ALTER TABLE runs
    DROP COLUMN deleted_at,
    ADD CONSTRAINT ck_runs_ticket CHECK (
        CASE WHEN status IN ('waiting_approval', 'succeeded') THEN ticket IS NOT NULL
             ELSE ticket IS NULL OR create_ticket END),
    ADD CONSTRAINT ck_runs_decision CHECK (
        decision IN ('approved', 'rejected') AND num_nulls(ticket, decided_by, decided_by_email, decided_at) = 0
        OR num_nonnulls(decision, decided_by, decided_by_email, decided_at) = 0);
