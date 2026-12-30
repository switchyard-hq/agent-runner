"""Works on queued runs, one at a time per call, so that a dead worker's run is finished by another."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Thread
from typing import Protocol
from uuid import UUID

from agent_runner.runs.run import Reason, RunFailedError, Ticket
from agent_runner.unavailable import UnavailableError

_LOG = logging.getLogger(__name__)

# The hold is extended this many times before it would end, so one missed beat costs nothing.
_BEATS_PER_HOLD = 3


@dataclass(frozen=True, slots=True)
class HeldRun:
    """A run this worker works on; holder tells its hold from any earlier one's."""

    id: UUID
    holder: UUID
    key_id: UUID
    goal: str
    model: str
    pickups: int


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

    def succeed(self, run: HeldRun, ticket: Ticket) -> None:
        """End the run with its result."""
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


class WorkOnRuns:
    """The worker's use case."""

    def __init__(self, queue: Queue, job: Job, hold_seconds: float, retry_seconds: float, pickups: int) -> None:
        self._queue = queue
        self._job = job
        self._hold_seconds = hold_seconds
        self._retry_seconds = retry_seconds
        self._pickups = pickups

    def work_on_next(self) -> bool:
        """Work on one run until it ends or has to wait; False if there was none."""
        run = self._queue.claim(self._hold_seconds)
        if run is None:
            return False
        named = {"run_id": str(run.id)}
        _LOG.info("run picked up", extra=named | {"pickups": run.pickups})
        try:
            with self._held(run):
                self._work_on(run)
        except HoldLostError:
            _LOG.info("run cancelled or taken over", extra=named)
            self._queue.forget_if_ended(run.id)
        return True

    def _work_on(self, run: HeldRun) -> None:
        named = {"run_id": str(run.id)}
        if run.pickups > self._pickups:
            self._fail(run, Reason.PICKUP_LIMIT)
            return
        try:
            ticket = self._job.work(run)
        except RunFailedError as error:
            self._fail(run, error.reason)
        except UnavailableError as error:
            wait = max(error.retry_after_seconds, self._retry_seconds * 2 ** (run.pickups - 1))
            _LOG.warning("run waits", extra=named, exc_info=error)
            self._queue.hand_back(run, wait, count_pickup=True)
        except StoppingError:
            self._queue.hand_back(run, 0, count_pickup=False)
        except HoldLostError:
            raise
        except Exception:  # noqa: BLE001 - unforeseen, so it may happen each time: end the run, do not repeat it
            _LOG.exception("run broke", extra=named)
            self._fail(run, Reason.INTERNAL_ERROR)
        else:
            self._queue.succeed(run, ticket)
            _LOG.info("run succeeded", extra=named)

    def _fail(self, run: HeldRun, reason: Reason) -> None:
        self._queue.fail(run, reason)
        _LOG.info("run failed", extra={"run_id": str(run.id), "reason": reason})

    @contextmanager
    def _held(self, run: HeldRun) -> Iterator[None]:
        """Extend the hold until the block ends."""
        done = Event()

        def beat() -> None:
            while not done.wait(self._hold_seconds / _BEATS_PER_HOLD):
                try:
                    if not self._queue.extend(run, self._hold_seconds):
                        return
                except UnavailableError:
                    _LOG.warning("hold not extended", extra={"run_id": str(run.id)})

        keeper = Thread(target=beat)
        keeper.start()
        try:
            yield
        finally:
            done.set()
            keeper.join()
