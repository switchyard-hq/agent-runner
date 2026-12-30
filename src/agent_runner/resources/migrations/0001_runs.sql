-- Every run and its steps. A run's row is also its place in the queue: a
-- worker holds it until held_until and keeps extending that, so the run of a
-- worker that died is picked up by another.
-- What the agents have found so far is kept apart, in the checkpoint tables
-- LangGraph makes itself, and is deleted when the run ends.
-- Naming: plural snake_case tables, snake_case columns, *_at for timestamps
-- (timestamptz, UTC), and named constraints: pk_, fk_, uq_, ck_, ix_.
CREATE TABLE runs (
    id              uuid        NOT NULL,
    team_id         uuid        NOT NULL,           -- team-manager's ID
    key_id          uuid        NOT NULL,           -- the key that pays; its ID, never the key
    idempotency_key text,
    goal            text        NOT NULL,           -- checked: holds nothing sensitive
    model           text        NOT NULL,
    status          text        NOT NULL DEFAULT 'queued',
    reason          text,                           -- why it failed
    ticket          jsonb,                          -- the result; checked too
    steps_taken     integer     NOT NULL DEFAULT 0,
    tokens_used     bigint      NOT NULL DEFAULT 0,
    pickups         integer     NOT NULL DEFAULT 0, -- how often a worker took it
    not_before      timestamptz NOT NULL DEFAULT now(),
    holder          uuid,                           -- of the current pickup
    held_until      timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    ended_at        timestamptz,
    CONSTRAINT pk_runs PRIMARY KEY (id),
    CONSTRAINT uq_runs_idempotency_key UNIQUE (team_id, idempotency_key),
    CONSTRAINT ck_runs_status CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    CONSTRAINT ck_runs_held CHECK ((status = 'running') = (holder IS NOT NULL AND held_until IS NOT NULL)),
    CONSTRAINT ck_runs_reason CHECK ((status = 'failed') = (reason IS NOT NULL)),
    CONSTRAINT ck_runs_ticket CHECK ((status = 'succeeded') = (ticket IS NOT NULL)),
    CONSTRAINT ck_runs_ended CHECK ((status IN ('succeeded', 'failed', 'cancelled')) = (ended_at IS NOT NULL))
);
-- The queue, and a team's open runs; ended runs are not in it.
CREATE INDEX ix_runs_open ON runs (created_at) WHERE status IN ('queued', 'running');

CREATE TABLE steps (
    run_id      uuid        NOT NULL,
    number      integer     NOT NULL,
    agent       text        NOT NULL,
    action      text        NOT NULL,           -- model, or a tool's name; never what was said
    tokens      integer     NOT NULL DEFAULT 0,
    started_at  timestamptz NOT NULL DEFAULT now(),
    ended_at    timestamptz,                    -- NULL: in work, or its worker died
    CONSTRAINT pk_steps PRIMARY KEY (run_id, number),
    CONSTRAINT fk_steps_run FOREIGN KEY (run_id) REFERENCES runs (id) ON DELETE CASCADE
);
