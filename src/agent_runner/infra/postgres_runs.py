"""Runs in PostgreSQL: their records, their queue, their steps, and the migrations."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from importlib.resources import as_file, files
from time import sleep
from typing import Any
from uuid import UUID, uuid4

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from yoyo import get_backend, read_migrations

from agent_runner.runs.manage import NewRun, TooManyRunsError
from agent_runner.runs.run import Reason, Run, RunFailedError, Source, Status, Step, Ticket
from agent_runner.runs.work import HeldRun, HoldLostError
from agent_runner.unavailable import UnavailableError

type Pool = ConnectionPool[psycopg.Connection[DictRow]]

# Held while migrating, so two processes starting together take turns.
_MIGRATION_LOCK = 0x6167656E74  # "agent"
_LOCK_POLL_SECONDS = 0.2
# Well within a Prometheus scrape, which would otherwise lose every metric.
_COUNT_TIMEOUT_SECONDS = 2
# LangGraph's tables with rows of a run.
_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


@dataclass(frozen=True, slots=True)
class RunLimits:
    """What one run may use, all its agents together."""

    steps: int
    tokens: int
    seconds: float


def migrate(dsn: str) -> None:
    """Apply the migrations that are missing, this service's and LangGraph's."""
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as connection:
        # Asked for again and again, not waited for: LangGraph builds its indexes
        # concurrently, which waits for every open statement, a waiting one included.
        while not _taken(connection):
            sleep(_LOCK_POLL_SECONDS)
        with as_file(files("agent_runner") / "resources/migrations") as folder:
            # yoyo picks its driver by the scheme.
            backend = get_backend(f"postgresql+psycopg://{dsn.partition('://')[2]}", migration_table="migrations")
            try:
                backend.apply_migrations(backend.to_apply(read_migrations(str(folder))))
            finally:
                backend.connection.close()
        PostgresSaver(connection).setup()


def _taken(connection: psycopg.Connection[DictRow]) -> bool:
    row = connection.execute("SELECT pg_try_advisory_lock(%s) AS taken", (_MIGRATION_LOCK,)).fetchone()
    return bool(row and row["taken"])


class PostgresRuns:
    """Implements runs.manage.Runs, runs.work.Queue and agents.crew.StepLog."""

    def __init__(self, pool: Pool, limits: RunLimits) -> None:
        self._pool = pool
        self._limits = limits

    @contextmanager
    def _transaction(self, timeout: float | None = None) -> Iterator[psycopg.Connection[DictRow]]:
        try:
            with self._pool.connection(timeout) as connection:
                yield connection
        except psycopg.OperationalError as err:
            raise UnavailableError from err

    # ---- For the team -------------------------------------------------------

    def add(self, new: NewRun, open_runs_per_team: int) -> Run:
        """Queue a run, or return the one that has its idempotency key; raise TooManyRunsError over the limit."""
        team_id = new.requester.team_id
        with self._transaction() as connection:
            # One at a time per team, or two requests could both take the last place.
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(team_id),))
            known = connection.execute(
                "SELECT id FROM runs WHERE team_id = %s AND idempotency_key = %s", (team_id, new.idempotency_key)
            ).fetchone()
            run_id = known["id"] if known else uuid4()
            if not known:
                counted = connection.execute(
                    "SELECT count(*) AS open FROM runs WHERE team_id = %s AND status IN ('queued', 'running')",
                    (team_id,),
                ).fetchone()
                if counted and counted["open"] >= open_runs_per_team:
                    raise TooManyRunsError
                connection.execute(
                    """
                    INSERT INTO runs (id, team_id, key_id, idempotency_key, goal, model)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (run_id, team_id, new.requester.key_id, new.idempotency_key, new.goal, new.model),
                )
        run = self.find(team_id, run_id)
        if run is None:
            raise UnavailableError
        return run

    def find(self, team_id: UUID, run_id: UUID) -> Run | None:
        """Return the team's run with its steps; None if there is none, or it is another team's."""
        with self._transaction() as connection:
            row = connection.execute(
                """
                SELECT id, status, reason, goal, model, created_at, started_at, ended_at,
                       steps_taken, tokens_used, ticket
                FROM runs WHERE id = %s AND team_id = %s
                """,
                (run_id, team_id),
            ).fetchone()
            if row is None:
                return None
            steps = connection.execute(
                """
                SELECT number, agent, action, tokens, started_at,
                       round(extract(epoch FROM ended_at - started_at) * 1000)::integer AS duration_ms
                FROM steps WHERE run_id = %s ORDER BY number
                """,
                (run_id,),
            ).fetchall()
        shown: dict[str, Any] = row | {
            "status": Status(row["status"]),
            "reason": Reason(row["reason"]) if row["reason"] else None,
            "ticket": _read_ticket(row["ticket"]) if row["ticket"] else None,
        }
        return Run(**shown, steps=tuple(Step(**step) for step in steps))

    def cancel(self, team_id: UUID, run_id: UUID) -> None:
        """End the team's run unless it has ended already."""
        with self._transaction() as connection:
            cancelled = connection.execute(
                """
                UPDATE runs SET status = 'cancelled', ended_at = now(), holder = NULL, held_until = NULL
                WHERE id = %s AND team_id = %s AND status IN ('queued', 'running')
                """,
                (run_id, team_id),
            )
            if cancelled.rowcount:
                _forget(connection, run_id)

    # ---- For workers --------------------------------------------------------

    def claim(self, hold_seconds: float) -> HeldRun | None:
        """Take the oldest run that waits, or whose worker has gone silent."""
        with self._transaction() as connection:
            row = connection.execute(
                """
                UPDATE runs
                SET status = 'running', holder = %(holder)s, held_until = now() + make_interval(secs => %(hold)s),
                    started_at = coalesce(started_at, now()), pickups = pickups + 1
                WHERE id = (
                    SELECT id FROM runs
                    WHERE (status = 'queued' AND not_before <= now()) OR (status = 'running' AND held_until < now())
                    ORDER BY created_at LIMIT 1
                    FOR UPDATE SKIP LOCKED -- a run another worker is taking is not waited for
                )
                RETURNING id, holder, key_id, goal, model, pickups
                """,
                {"holder": uuid4(), "hold": hold_seconds},
            ).fetchone()
        return HeldRun(**row) if row else None

    def extend(self, run: HeldRun, hold_seconds: float) -> bool:
        """Keep the run for longer; False once the hold is lost."""
        with self._transaction() as connection:
            kept = connection.execute(
                "UPDATE runs SET held_until = now() + make_interval(secs => %s) WHERE id = %s AND holder = %s",
                (hold_seconds, run.id, run.holder),
            )
        return bool(kept.rowcount)

    def succeed(self, run: HeldRun, ticket: Ticket) -> None:
        """End the run with its result."""
        self._end(run, Status.SUCCEEDED, None, Jsonb(asdict(ticket)))

    def fail(self, run: HeldRun, reason: Reason) -> None:
        """End the run without one."""
        self._end(run, Status.FAILED, reason, None)

    def _end(self, run: HeldRun, status: Status, reason: Reason | None, ticket: Jsonb | None) -> None:
        with self._transaction() as connection:
            ended = connection.execute(
                """
                UPDATE runs
                SET status = %s, reason = %s, ticket = %s, ended_at = now(), holder = NULL, held_until = NULL
                WHERE id = %s AND holder = %s
                """,
                (status, reason, ticket, run.id, run.holder),
            )
            if not ended.rowcount:
                raise HoldLostError
            _forget(connection, run.id)

    def hand_back(self, run: HeldRun, wait_seconds: float, *, count_pickup: bool) -> None:
        """Queue the run again, to go on after wait_seconds."""
        with self._transaction() as connection:
            handed_back = connection.execute(
                """
                UPDATE runs
                SET status = 'queued', holder = NULL, held_until = NULL,
                    not_before = now() + make_interval(secs => %s), pickups = pickups - %s
                WHERE id = %s AND holder = %s
                """,
                (wait_seconds, 0 if count_pickup else 1, run.id, run.holder),
            )
        if not handed_back.rowcount:
            raise HoldLostError

    def forget_if_ended(self, run_id: UUID) -> None:
        """Delete what is kept to resume the run, if it has ended."""
        with self._transaction() as connection:
            if connection.execute("SELECT 1 FROM runs WHERE id = %s AND ended_at IS NOT NULL", (run_id,)).fetchone():
                _forget(connection, run_id)

    # ---- For the agents -----------------------------------------------------

    def begin_step(self, run: HeldRun, agent: str, action: str) -> int:
        """Count and record a step before it is taken, unless the run may take no more; return its number."""
        with self._transaction() as connection:
            # In one statement, so that agents working side by side cannot pass the limits together.
            row = connection.execute(
                """
                UPDATE runs SET steps_taken = steps_taken + 1 WHERE id = %s AND holder = %s
                RETURNING steps_taken, tokens_used, extract(epoch FROM now() - started_at) AS seconds
                """,
                (run.id, run.holder),
            ).fetchone()
            if row is None:
                raise HoldLostError
            # Raising undoes the update: a step that is not taken is not counted.
            if row["steps_taken"] > self._limits.steps:
                raise RunFailedError(Reason.STEP_LIMIT)
            if row["tokens_used"] >= self._limits.tokens:
                raise RunFailedError(Reason.TOKEN_LIMIT)
            if row["seconds"] >= self._limits.seconds:
                raise RunFailedError(Reason.TIME_LIMIT)
            number = int(row["steps_taken"])
            connection.execute(
                "INSERT INTO steps (run_id, number, agent, action) VALUES (%s, %s, %s, %s)",
                (run.id, number, agent, action),
            )
        return number

    def end_step(self, run: HeldRun, number: int, tokens: int) -> None:
        """Record that a step is done, and what it used."""
        with self._transaction() as connection:
            connection.execute("UPDATE runs SET tokens_used = tokens_used + %s WHERE id = %s", (tokens, run.id))
            connection.execute(
                "UPDATE steps SET tokens = %s, ended_at = now() WHERE run_id = %s AND number = %s",
                (tokens, run.id, number),
            )

    # ---- For operators ------------------------------------------------------

    def count_open(self) -> dict[Status, int]:
        """Return how many runs wait and how many are in work."""
        with self._transaction(_COUNT_TIMEOUT_SECONDS) as connection:
            rows = connection.execute(
                "SELECT status, count(*) AS runs FROM runs WHERE status IN ('queued', 'running') GROUP BY status"
            ).fetchall()
        return {Status(row["status"]): row["runs"] for row in rows}

    def ping(self) -> None:
        """Raise UnavailableError unless the database answers."""
        with self._transaction() as connection:
            connection.execute("SELECT 1")


def _forget(connection: psycopg.Connection[DictRow], run_id: UUID) -> None:
    """Delete what the agents had found so far: once a run has ended, only its ticket stays."""
    for table in _CHECKPOINT_TABLES:
        connection.execute(
            psycopg.sql.SQL("DELETE FROM {} WHERE thread_id = %s").format(psycopg.sql.Identifier(table)), (str(run_id),)
        )


def _read_ticket(stored: DictRow) -> Ticket:
    return Ticket(stored["title"], stored["body"], tuple(Source(**source) for source in stored["sources"]))
