"""What Prometheus reads from each process: how many runs wait, and how many ended and how."""

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from uuid import UUID

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, ProcessCollector, disable_created_metrics
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

from agent_runner.agents.agent_toolkit import MODEL_ACTION, SEARCH_ACTION, StepLog
from agent_runner.errors import UnavailableError
from agent_runner.runs.run import Reason, Status, Ticket
from agent_runner.runs.work_on_runs import HeldRun, Queue

_LOG = logging.getLogger(__name__)

# The same names as the other services' (switchyard-platform's README lists them all).
_METRIC_PREFIX = "switchyard_"
_SERVICE_PREFIX = f"{_METRIC_PREFIX}agent_"

_REQUEST_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)


def new_registry() -> CollectorRegistry:
    """Return a registry holding the process's own memory and CPU."""
    # Else every counter has a second series, which nothing reads.
    disable_created_metrics()  # type: ignore[no-untyped-call]
    registry = CollectorRegistry()
    ProcessCollector(registry=registry)
    return registry


class HttpMetrics:
    """Implements rest.RequestObserver."""

    def __init__(self, registry: CollectorRegistry) -> None:
        self._requests = Counter(
            f"{_METRIC_PREFIX}http_requests",
            "HTTP requests, by route pattern, method and status.",
            ["route", "method", "status"],
            registry=registry,
        )
        self._duration = Histogram(
            f"{_METRIC_PREFIX}http_request_duration_seconds",
            "HTTP request duration, by route pattern and method.",
            ["route", "method"],
            buckets=_REQUEST_BUCKETS,
            registry=registry,
        )
        self._inflight = Gauge(f"{_METRIC_PREFIX}inflight_requests", "HTTP requests being served.", registry=registry)

    def request_started(self) -> None:
        """Count a request in flight."""
        self._inflight.inc()

    def request_finished(self, route: str, method: str, status: int, seconds: float) -> None:
        """Count a finished request."""
        self._inflight.dec()
        self._requests.labels(route, method, str(status)).inc()
        self._duration.labels(route, method).observe(seconds)


def add_key_age(age_seconds: Callable[[], float], registry: CollectorRegistry) -> None:
    """Report how old the key snapshot is; the gateways' alert on it covers this service too."""
    gauge = Gauge(
        f"{_METRIC_PREFIX}policy_snapshot_age_seconds",
        "Age of the key snapshot; 0 before the first load.",
        registry=registry,
    )
    gauge.set_function(age_seconds)


class _ReadWhenAsked(Collector):
    """Reads state kept elsewhere at each scrape."""

    def describe(self) -> Iterable[GaugeMetricFamily]:
        """Return nothing, so that registering reads nothing yet."""
        return []


class OpenRunMetrics(_ReadWhenAsked):
    """How many runs wait, are in work, and wait for a person.

    The api reports them, not the worker: a worker that is down could not say
    that its runs pile up.
    """

    def __init__(self, count_open: Callable[[], Mapping[Status, int]]) -> None:
        self._count_open = count_open

    def collect(self) -> Iterator[GaugeMetricFamily]:
        """Ask the database; without an answer leave the numbers out."""
        try:
            counts = self._count_open()
        except UnavailableError:
            _LOG.warning("open runs not counted", exc_info=True)
            return
        runs = GaugeMetricFamily(
            f"{_SERVICE_PREFIX}open_runs", "Runs that have not ended, by status.", labels=["status"]
        )
        for status in (Status.QUEUED, Status.RUNNING, Status.WAITING_APPROVAL):
            runs.add_metric([status], counts.get(status, 0))
        yield runs


class CountedQueue:
    """A Queue that counts how runs end."""

    def __init__(self, queue: Queue, registry: CollectorRegistry) -> None:
        self._queue = queue
        self._ended = Counter(
            f"{_SERVICE_PREFIX}runs_ended",
            "Runs this worker ended, by result: succeeded, or why it failed.",
            ["result"],
            registry=registry,
        )
        self._waits = Counter(
            f"{_SERVICE_PREFIX}runs_handed_back",
            "Runs put back in the queue to wait for a service, or because the worker stopped.",
            registry=registry,
        )
        # Present from the start, so that the first run already counts as an increase.
        for result in (Status.SUCCEEDED, *(reason for reason in Reason if reason is not Reason.REJECTED)):
            self._ended.labels(result)

    def claim(self, hold_seconds: float) -> HeldRun | None:
        """Take the oldest run that waits, or whose worker has gone silent."""
        return self._queue.claim(hold_seconds)

    def extend(self, run: HeldRun, hold_seconds: float) -> bool:
        """Keep the run for longer; False once the hold is lost."""
        return self._queue.extend(run, hold_seconds)

    def succeed(self, run: HeldRun, ticket: Ticket, ticket_url: str | None = None) -> None:
        """End the run with its result."""
        self._queue.succeed(run, ticket, ticket_url)
        self._ended.labels(Status.SUCCEEDED).inc()

    def ask_approval(self, run: HeldRun, ticket: Ticket, seconds: float) -> None:
        """Put the run aside until a person decides about its ticket, for at most this long."""
        self._queue.ask_approval(run, ticket, seconds)

    def expire_approvals(self) -> int:
        """End the runs nobody decided about in time; return how many."""
        expired = self._queue.expire_approvals()
        self._ended.labels(Reason.APPROVAL_EXPIRED).inc(expired)
        return expired

    def delete_old(self, keep_days: int) -> int:
        """Remove the text of runs that ended longer ago than this; return how many."""
        return self._queue.delete_old(keep_days)

    def fail(self, run: HeldRun, reason: Reason) -> None:
        """End the run without one."""
        self._queue.fail(run, reason)
        self._ended.labels(reason).inc()

    def hand_back(self, run: HeldRun, wait_seconds: float, *, count_pickup: bool) -> None:
        """Queue the run again, to go on after wait_seconds."""
        self._queue.hand_back(run, wait_seconds, count_pickup=count_pickup)
        self._waits.inc()

    def forget_if_ended(self, run_id: UUID) -> None:
        """Delete what is kept to resume the run, if it has ended."""
        self._queue.forget_if_ended(run_id)


class CountedSteps:
    """A StepLog that counts steps, which tells agents at work from stuck ones."""

    def __init__(self, steps: StepLog, registry: CollectorRegistry) -> None:
        self._steps = steps
        self._taken = Counter(
            f"{_SERVICE_PREFIX}steps",
            "Steps the agents began: model calls and searches.",
            ["action"],
            registry=registry,
        )
        for action in (MODEL_ACTION, SEARCH_ACTION):
            self._taken.labels(action)

    def begin_step(self, run: HeldRun, agent: str, action: str) -> int:
        """Record a step before it is taken, unless the run may take no more; return its number."""
        number = self._steps.begin_step(run, agent, action)
        self._taken.labels(action).inc()
        return number

    def end_step(self, run: HeldRun, number: int, tokens: int) -> None:
        """Record that a step is done, and what it used."""
        self._steps.end_step(run, number, tokens)
