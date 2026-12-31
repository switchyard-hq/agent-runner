-- Finished runs are listed, and a team's next run is told of its similar ones.
-- So a team can delete a run: its text goes, while what was spent and who
-- decided stays. The rules stand here too, so that no text is left behind.
ALTER TABLE runs
    ADD COLUMN deleted_at timestamptz, -- by its team
    DROP CONSTRAINT ck_runs_ticket,
    DROP CONSTRAINT ck_runs_decision,
    ADD CONSTRAINT ck_runs_deleted CHECK (
        deleted_at IS NULL OR (ended_at IS NOT NULL AND goal = '' AND idempotency_key IS NULL)),
    ADD CONSTRAINT ck_runs_ticket CHECK (
        CASE WHEN deleted_at IS NOT NULL THEN ticket IS NULL
             WHEN status IN ('waiting_approval', 'succeeded') THEN ticket IS NOT NULL
             ELSE ticket IS NULL OR create_ticket END),
    ADD CONSTRAINT ck_runs_decision CHECK (
        decision IN ('approved', 'rejected') AND num_nulls(decided_by, decided_by_email, decided_at) = 0
            AND (ticket IS NOT NULL OR deleted_at IS NOT NULL)
        OR num_nonnulls(decision, decided_by, decided_by_email, decided_at) = 0);

CREATE INDEX ix_runs_created ON runs (created_at, id);
CREATE INDEX ix_runs_team ON runs (team_id, created_at, id);
