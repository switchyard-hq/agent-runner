"""Works on queued runs, one at a time per call, so that a dead worker's run is finished by another."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Thread
from typing import Protocol
from uuid import UUID

from agent_runner.errors import UnavailableError
from agent_runner.runs.run import Reason, RunFailedError, Ticket

_LOG = logging.getLogger(__name__)

# The hold is extended this many times before it would end, so one missed extension costs nothing.
_EXTENSIONS_PER_HOLD = 3


@dataclass(frozen=True, slots=True)
class HeldRun:
    """A run this worker works on; holder tells its hold from any earlier one's."""

    id: UUID
    holder: UUID
    key_id: UUID
    goal: str
    model: str
    pickups: int
    create_ticket: bool
    approved_ticket: Ticket | None  # what a person approved: only creating it is left


class HoldLostError(Exception):
    """The run was cancelled, or another worker has it: stop, and record nothing."""


class StoppingError(Exception):
    """The process is about to stop: hand the run back."""


class Queue(Protocol):
    """Gives runs to workers. Ending a run or handing it back raises HoldLostError once the hold is lost."""

    def claim(self, hold_seconds: float) -> HeldRun | None:
        """Take the oldest run that waits, or whose worker has gone silent."""
        ...

    def extend(self, run: HeldRun, hold_seconds: float) -> bool:
        """Keep the run for longer; False once the hold is lost."""
        ...

    def succeed(self, run: HeldRun, ticket: Ticket, ticket_url: str | None = None) -> None:
        """End the run with its result."""
        ...

    def ask_approval(self, run: HeldRun, ticket: Ticket, seconds: float) -> None:
        """Put the run aside until a person decides about its ticket, for at most this long."""
        ...

    def expire_approvals(self) -> int:
        """End the runs nobody decided about in time; return how many."""
        ...

    def delete_old(self, keep_days: int) -> int:
        """Remove the text of runs that ended longer ago than this; return how many."""
        ...

    def fail(self, run: HeldRun, reason: Reason) -> None:
        """End the run without one."""
        ...

    def hand_back(self, run: HeldRun, wait_seconds: float, *, count_pickup: bool) -> None:
        """Queue the run again, to go on after wait_seconds."""
        ...

    def forget_if_ended(self, run_id: UUID) -> None:
        """Delete what is kept to resume the run, if it has ended."""
        ...


class Job(Protocol):
    """What the agents do."""

    def work(self, run: HeldRun) -> Ticket:
        """Start or resume the run and return its result."""
        ...


class TicketSystem(Protocol):
    """Where approved tickets go."""

    def create(self, run_id: UUID, ticket: Ticket) -> str | None:
        """Create the ticket, once per run however often it is called; return its address if it has one."""
        ...


@dataclass(frozen=True, slots=True)
class WorkLimits:
    """How long things may take, and how often they are tried."""

    hold_seconds: float
    retry_seconds: float
    pickups: int
    approval_seconds: float
    keep_days: int


class WorkOnRuns:
    """The worker's use case."""

    def __init__(self, queue: Queue, job: Job, tickets: TicketSystem | None, limits: WorkLimits) -> None:
        self._queue = queue
        self._job = job
        self._tickets = tickets
        self._limits = limits

    def work_on_next(self) -> bool:
        """Work on one run until it ends or has to wait; False if there was none."""
        if expired := self._queue.expire_approvals():
            _LOG.info("approvals expired", extra={"runs": expired})
        if deleted := self._queue.delete_old(self._limits.keep_days):
            _LOG.info("old runs deleted", extra={"runs": deleted})
        run = self._queue.claim(self._limits.hold_seconds)
        if run is None:
            return False
        log_fields = {"run_id": str(run.id)}
        _LOG.info("run picked up", extra=log_fields | {"pickups": run.pickups})
        try:
            with self._held(run):
                self._work_on(run)
        except HoldLostError:
            _LOG.info("run cancelled or taken over", extra=log_fields)
            self._queue.forget_if_ended(run.id)
        return True

    def _work_on(self, run: HeldRun) -> None:
        log_fields = {"run_id": str(run.id)}
        if run.pickups > self._limits.pickups:
            self._fail(run, Reason.PICKUP_LIMIT)
            return
        try:
            self._advance(run)
        except RunFailedError as error:
            self._fail(run, error.reason)
        except UnavailableError as error:
            wait = max(error.retry_after_seconds, self._limits.retry_seconds * 2 ** (run.pickups - 1))
            _LOG.warning("run waits", extra=log_fields, exc_info=error)
            self._queue.hand_back(run, wait, count_pickup=True)
        except StoppingError:
            self._queue.hand_back(run, 0, count_pickup=False)
        except HoldLostError:
            raise
        except Exception:  # noqa: BLE001 - unforeseen, so it may happen each time: end the run, do not repeat it
            _LOG.exception("run broke", extra=log_fields)
            self._fail(run, Reason.INTERNAL_ERROR)

    def _advance(self, run: HeldRun) -> None:
        """Have the ticket drafted, or created once a person has approved it. No agent takes part in the second."""
        log_fields = {"run_id": str(run.id)}
        if run.approved_ticket:
            if self._tickets is None:  # the address was taken away since
                raise UnavailableError
            address = self._tickets.create(run.id, run.approved_ticket)
            self._queue.succeed(run, run.approved_ticket, address)
            _LOG.info("ticket created", extra=log_fields)
            return
        ticket = self._job.work(run)
        if run.create_ticket:
            self._queue.ask_approval(run, ticket, self._limits.approval_seconds)
            _LOG.info("run waits for approval", extra=log_fields)
        else:
            self._queue.succeed(run, ticket)
            _LOG.info("run succeeded", extra=log_fields)

    def _fail(self, run: HeldRun, reason: Reason) -> None:
        self._queue.fail(run, reason)
        _LOG.info("run failed", extra={"run_id": str(run.id), "reason": reason})

    @contextmanager
    def _held(self, run: HeldRun) -> Iterator[None]:
        """Extend the hold until the block ends."""
        finished = Event()

        def keep_extending() -> None:
            while not finished.wait(self._limits.hold_seconds / _EXTENSIONS_PER_HOLD):
                try:
                    if not self._queue.extend(run, self._limits.hold_seconds):
                        return
                except UnavailableError:
                    _LOG.warning("hold not extended", extra={"run_id": str(run.id)}, exc_info=True)

        extender = Thread(target=keep_extending)
        extender.start()
        try:
            yield
        finally:
            finished.set()
            extender.join()
