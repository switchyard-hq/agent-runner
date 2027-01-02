-- Workers look for runs old enough to delete each time they look for work.
CREATE INDEX ix_runs_kept ON runs (ended_at) WHERE deleted_at IS NULL;
