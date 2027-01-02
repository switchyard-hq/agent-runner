"""Runs in PostgreSQL: their records, their queue, their steps, and the migrations."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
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

from agent_runner.errors import UnavailableError
from agent_runner.runs.approve_tickets import Approver, NoSuchRunError, NotWaitingError, WaitingTicket
from agent_runner.runs.manage_runs import NewRun, NotEndedError, TooManyRunsError
from agent_runner.runs.run import (
    Approval,
    Decision,
    EarlierRun,
    Reason,
    Run,
    RunFailedError,
    Source,
    Status,
    Step,
    Ticket,
)
from agent_runner.runs.run_history import ListedRun, RunFilter
from agent_runner.runs.work_on_runs import HeldRun, HoldLostError

type Pool = ConnectionPool[psycopg.Connection[DictRow]]

# Held while migrating, so two processes starting together take turns.
_MIGRATION_LOCK = 0x6167656E74  # "agent"
_LOCK_POLL_SECONDS = 0.2
# Well within a Prometheus scrape, which would otherwise lose every metric.
_COUNT_TIMEOUT_SECONDS = 2
# How many of a team's newest finished runs are compared, so that a long history cannot slow a run down.
_MOST_COMPARED_RUNS = 1000
# The share of words two goals have in common above which they are alike: more than one in four.
_LEAST_SIMILARITY = 0.25
# Removes a run's text; what it used and who decided about its ticket stays.
_DELETE_TEXT = "UPDATE runs SET deleted_at = now(), goal = '', ticket = NULL, idempotency_key = NULL "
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
    """Every run, for all who use them.

    Implements manage_runs.Runs, run_history.StoredRuns, approve_tickets.WaitingTickets, work_on_runs.Queue,
    agent_toolkit.Memory and agent_toolkit.StepLog.
    """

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
                    "SELECT count(*) AS open FROM runs WHERE team_id = %s AND ended_at IS NULL",
                    (team_id,),
                ).fetchone()
                if counted and counted["open"] >= open_runs_per_team:
                    raise TooManyRunsError
                connection.execute(
                    """
                    INSERT INTO runs (id, team_id, key_id, idempotency_key, goal, model, create_ticket)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        run_id,
                        team_id,
                        new.requester.key_id,
                        new.idempotency_key,
                        new.goal,
                        new.model,
                        new.create_ticket,
                    ),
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
                       steps_taken, tokens_used, create_ticket, ticket, ticket_url, decide_by, decision, decided_at
                FROM runs WHERE id = %s AND team_id = %s AND deleted_at IS NULL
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
        approval = _read_approval(row.pop("decide_by"), row.pop("decision"), row.pop("decided_at"))
        shown: dict[str, Any] = row | {
            "approval": approval,
            "status": Status(row["status"]),
            "reason": Reason(row["reason"]) if row["reason"] else None,
            "ticket": _read_ticket(row["ticket"]) if row["ticket"] else None,
        }
        return Run(**shown, steps=tuple(Step(**step) for step in steps))

    def cancel(self, team_id: UUID, run_id: UUID) -> None:
        """End the team's run unless it has ended already, or its ticket is approved."""
        with self._transaction() as connection:
            cancelled = connection.execute(
                """
                UPDATE runs SET status = 'cancelled', ended_at = now(), holder = NULL, held_until = NULL
                WHERE id = %s AND team_id = %s AND ended_at IS NULL
                    AND decision IS NULL -- an approved ticket may be on its way already
                """,
                (run_id, team_id),
            )
            if cancelled.rowcount:
                _forget(connection, run_id)

    def delete(self, team_id: UUID, run_id: UUID) -> bool:
        """Remove the text of the team's run; False if it has none such, NotEndedError while it is open."""
        with self._transaction() as connection:
            deleted = connection.execute(
                _DELETE_TEXT + "WHERE id = %s AND team_id = %s AND deleted_at IS NULL AND ended_at IS NOT NULL",
                (run_id, team_id),
            )
        if deleted.rowcount:
            return True
        if self.find(team_id, run_id):
            raise NotEndedError
        return False

    def list_of_team(self, team_id: UUID, run_filter: RunFilter, limit: int) -> Sequence[ListedRun]:
        """Return the team's runs, the newest first, without deleted ones."""
        return self._list(team_id, run_filter, limit, with_deleted=False)

    # ---- For approvers ------------------------------------------------------

    def list_of_all(self, team_id: UUID | None, run_filter: RunFilter, limit: int) -> Sequence[ListedRun]:
        """Return every team's runs, or one team's, the newest first, with deleted ones."""
        return self._list(team_id, run_filter, limit, with_deleted=True)

    def _list(
        self, team_id: UUID | None, run_filter: RunFilter, limit: int, *, with_deleted: bool
    ) -> Sequence[ListedRun]:
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT id, team_id, status, reason, CASE WHEN deleted_at IS NULL THEN goal END AS goal, model,
                       created_at, started_at, ended_at, steps_taken, tokens_used, create_ticket, decision,
                       decided_by_email AS decided_by, ticket_url
                FROM runs
                WHERE (%(team_id)s::uuid IS NULL OR team_id = %(team_id)s)
                    AND (%(status)s::text IS NULL OR status = %(status)s)
                    AND (%(with_deleted)s OR deleted_at IS NULL)
                    AND (%(before)s::uuid IS NULL
                         OR (created_at, id) < (SELECT created_at, id FROM runs WHERE id = %(before)s))
                ORDER BY created_at DESC, id DESC LIMIT %(limit)s
                """,
                {
                    "team_id": team_id,
                    "status": run_filter.status,
                    "before": run_filter.before,
                    "with_deleted": with_deleted,
                    "limit": limit,
                },
            ).fetchall()
        return [_read_listed(row) for row in rows]

    def list_waiting(self, limit: int) -> Sequence[WaitingTicket]:
        """Return the tickets that wait for a decision, the oldest first."""
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT id AS run_id, team_id, goal, ticket, created_at, decide_by FROM runs
                WHERE status = 'waiting_approval' AND decide_by > now()
                ORDER BY created_at LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [WaitingTicket(ticket=_read_ticket(row.pop("ticket")), **row) for row in rows]

    def decide(self, run_id: UUID, decision: Decision, approver: Approver) -> None:
        """Queue the run to have its ticket created, or end it; the first decision stands."""
        approved = decision is Decision.APPROVED
        with self._transaction() as connection:
            decided = connection.execute(
                """
                UPDATE runs
                SET status = %(status)s, reason = %(reason)s, decision = %(decision)s, decided_by = %(id)s,
                    decided_by_email = %(email)s, decided_at = now(), pickups = 0, not_before = now(),
                    ended_at = CASE WHEN %(approved)s THEN NULL ELSE now() END
                WHERE id = %(run_id)s AND status = 'waiting_approval' AND decide_by > now()
                """,
                {
                    "status": Status.QUEUED if approved else Status.FAILED,
                    "reason": None if approved else Reason.REJECTED,
                    "decision": decision,
                    "id": approver.id,
                    "email": approver.email,
                    "approved": approved,
                    "run_id": run_id,
                },
            )
            if decided.rowcount:
                return
            if connection.execute("SELECT 1 FROM runs WHERE id = %s", (run_id,)).fetchone():
                raise NotWaitingError
        raise NoSuchRunError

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
                RETURNING id, holder, key_id, goal, model, pickups, create_ticket,
                          CASE WHEN decision = 'approved' THEN ticket END AS approved_ticket
                """,
                {"holder": uuid4(), "hold": hold_seconds},
            ).fetchone()
        if row is None:
            return None
        approved = row.pop("approved_ticket")
        return HeldRun(approved_ticket=_read_ticket(approved) if approved else None, **row)

    def extend(self, run: HeldRun, hold_seconds: float) -> bool:
        """Keep the run for longer; False once the hold is lost."""
        with self._transaction() as connection:
            kept = connection.execute(
                "UPDATE runs SET held_until = now() + make_interval(secs => %s) WHERE id = %s AND holder = %s",
                (hold_seconds, run.id, run.holder),
            )
        return bool(kept.rowcount)

    def succeed(self, run: HeldRun, ticket: Ticket, ticket_url: str | None = None) -> None:
        """End the run with its result."""
        with self._ending(run) as connection:
            connection.execute(
                """
                UPDATE runs
                SET status = 'succeeded', ticket = %s, ticket_url = %s, ended_at = now(), holder = NULL,
                    held_until = NULL
                WHERE id = %s
                """,
                (Jsonb(asdict(ticket)), ticket_url, run.id),
            )

    def ask_approval(self, run: HeldRun, ticket: Ticket, seconds: float) -> None:
        """Put the run aside until a person decides about its ticket, for at most this long."""
        with self._ending(run) as connection:
            connection.execute(
                """
                UPDATE runs
                SET status = 'waiting_approval', ticket = %s, decide_by = now() + make_interval(secs => %s),
                    holder = NULL, held_until = NULL
                WHERE id = %s
                """,
                (Jsonb(asdict(ticket)), seconds, run.id),
            )

    def expire_approvals(self) -> int:
        """End the runs nobody decided about in time; return how many."""
        with self._transaction() as connection:
            return connection.execute(
                """
                UPDATE runs SET status = 'failed', reason = 'approval_expired', ended_at = now()
                WHERE status = 'waiting_approval' AND decide_by <= now()
                """
            ).rowcount

    def delete_old(self, keep_days: int) -> int:
        """Remove the text of runs that ended longer ago than this; return how many."""
        with self._transaction() as connection:
            return connection.execute(
                _DELETE_TEXT + "WHERE deleted_at IS NULL AND ended_at < now() - make_interval(days => %s)",
                (keep_days,),
            ).rowcount

    def fail(self, run: HeldRun, reason: Reason) -> None:
        """End the run without one."""
        with self._ending(run) as connection:
            connection.execute(
                """
                UPDATE runs SET status = 'failed', reason = %s, ended_at = now(), holder = NULL, held_until = NULL
                WHERE id = %s
                """,
                (reason, run.id),
            )

    @contextmanager
    def _ending(self, run: HeldRun) -> Iterator[psycopg.Connection[DictRow]]:
        """Open a transaction that ends the agents' work, if the run is still held; what they had found is deleted."""
        with self._transaction() as connection:
            held = connection.execute(
                "SELECT 1 FROM runs WHERE id = %s AND holder = %s FOR UPDATE", (run.id, run.holder)
            ).fetchone()
            if held is None:
                raise HoldLostError
            yield connection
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

    def recall(self, run: HeldRun, most: int) -> Sequence[EarlierRun]:
        """Return finished runs with a goal like the run's, the likest first.

        The run's own row says whose they are: nothing a model or a file says can name another team.
        """
        with self._transaction() as connection:
            rows = connection.execute(
                """
                WITH current AS (
                    SELECT team_id, tsvector_to_array(to_tsvector('english', goal)) AS words
                    FROM runs WHERE id = %(id)s
                ), newest AS (
                    SELECT goal, ticket, created_at FROM runs
                    WHERE team_id = (SELECT team_id FROM current)
                        AND status = 'succeeded' AND deleted_at IS NULL AND id <> %(id)s
                    ORDER BY created_at DESC LIMIT %(compared)s
                ), earlier AS (
                    SELECT DISTINCT ON (goal) *,
                           tsvector_to_array(to_tsvector('english', concat_ws(' ', goal, ticket->>'title'))) AS words
                    FROM newest ORDER BY goal, created_at DESC
                )
                SELECT earlier.goal, earlier.ticket
                FROM current, earlier, LATERAL (
                    SELECT 2.0 * count(*) / greatest(cardinality(current.words) + cardinality(earlier.words), 1)
                        AS likeness
                    FROM unnest(current.words) AS word WHERE word = ANY (earlier.words)
                ) AS compared
                WHERE likeness > %(alike)s
                ORDER BY likeness DESC, earlier.created_at DESC LIMIT %(most)s
                """,
                {"id": run.id, "compared": _MOST_COMPARED_RUNS, "alike": _LEAST_SIMILARITY, "most": most},
            ).fetchall()
        return [_read_earlier(row["goal"], _read_ticket(row["ticket"])) for row in rows]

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
        """Return how many runs have not ended, by status."""
        with self._transaction(_COUNT_TIMEOUT_SECONDS) as connection:
            rows = connection.execute(
                "SELECT status, count(*) AS runs FROM runs WHERE ended_at IS NULL GROUP BY status"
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


def _read_earlier(goal: str, ticket: Ticket) -> EarlierRun:
    return EarlierRun(goal, ticket.title, tuple(dict.fromkeys(source.document for source in ticket.sources)))


def _read_listed(row: DictRow) -> ListedRun:
    shown: dict[str, Any] = row | {
        "status": Status(row["status"]),
        "reason": Reason(row["reason"]) if row["reason"] else None,
        "decision": Decision(row["decision"]) if row["decision"] else None,
    }
    return ListedRun(**shown)


def _read_approval(decide_by: datetime | None, decision: str | None, decided_at: datetime | None) -> Approval | None:
    if decide_by is None:
        return None
    return Approval(decide_by, Decision(decision) if decision else None, decided_at)
