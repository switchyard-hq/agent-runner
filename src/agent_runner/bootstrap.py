"""Builds everything from the settings and runs one of the two processes."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread

import httpx
import psycopg
import uvicorn
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from prometheus_client import start_http_server
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from agent_runner.agents.agent_toolkit import AgentServices
from agent_runner.agents.draft_ticket import DelegationLimits, DraftTicket
from agent_runner.config import Config, read_optional_secret, read_secret, read_token
from agent_runner.errors import UnavailableError
from agent_runner.infra.console_sessions import ConsoleSessions
from agent_runner.infra.gateway_model import GatewayModel
from agent_runner.infra.key_directory import KeyDirectory
from agent_runner.infra.knowledge_base import KnowledgeBase
from agent_runner.infra.metrics import (
    CountedQueue,
    CountedSteps,
    HttpMetrics,
    OpenRunMetrics,
    add_key_age,
    new_registry,
)
from agent_runner.infra.postgres_runs import Pool, PostgresRuns, RunLimits, migrate
from agent_runner.infra.rest_api import add_metrics, create_app
from agent_runner.infra.rest_console_api import add_console_routes
from agent_runner.infra.ticket_webhook import TicketWebhook
from agent_runner.runs.approve_tickets import ApproveTickets
from agent_runner.runs.manage_runs import ManageRuns
from agent_runner.runs.run_history import RunHistory
from agent_runner.runs.work_on_runs import WorkLimits, WorkOnRuns

_LOG = logging.getLogger(__name__)


@contextmanager
def _database(config: Config) -> Iterator[Pool]:
    dsn = read_secret(config.database.dsn_env)
    migrate(dsn)
    with ConnectionPool(
        dsn,
        connection_class=psycopg.Connection[DictRow],
        kwargs={"row_factory": dict_row},
        min_size=1,
        max_size=config.database.max_connections,
        open=True,
    ) as pool:
        yield pool


@contextmanager
def _checkpoints(config: Config) -> Iterator[PostgresSaver]:
    """Open where LangGraph saves what the agents have found so far."""
    with ConnectionPool(
        read_secret(config.database.dsn_env),
        connection_class=psycopg.Connection[DictRow],
        kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": 0},  # as LangGraph asks
        min_size=1,
        max_size=config.worker.runs_at_once,
        open=True,
    ) as pool:
        # None: load plain values only, never an object a row names.
        yield PostgresSaver(pool, serde=JsonPlusSerializer(allowed_msgpack_modules=None))


def _run_limits(config: Config) -> RunLimits:
    return RunLimits(config.limits.steps, config.limits.tokens, config.limits.seconds)


def _client(url: str, timeout_seconds: float, token: str) -> httpx.Client:
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout_seconds)


def run_api(config: Config, stop: Event) -> None:
    """Take and show runs until stop is set, then finish the requests in hand."""
    token = read_token(config.internal_api.service_token_env)
    team_manager = _client(config.team_manager.url, config.team_manager.timeout_seconds, token)
    knowledge_base = _client(config.knowledge_base.url, config.knowledge_base.timeout_seconds, token)
    with team_manager, knowledge_base, _database(config) as pool:
        keys = KeyDirectory(team_manager, config.team_manager.refresh_seconds)
        refresher = Thread(target=keys.run, args=(stop,))
        refresher.start()
        runs = PostgresRuns(pool, _run_limits(config))
        manager = ManageRuns(
            runs,
            KnowledgeBase(knowledge_base),
            config.limits.open_runs_per_team,
            creates_tickets=bool(read_optional_secret(config.tickets.url_env)),
        )
        history = RunHistory(runs)
        app = create_app(manager, history, keys, config.llm_gateway.default_model, [runs.ping])
        add_console_routes(app, ApproveTickets(runs), history, ConsoleSessions(team_manager))
        registry = new_registry()
        add_metrics(app, HttpMetrics(registry), registry)
        add_key_age(keys.age_seconds, registry)
        registry.register(OpenRunMetrics(runs.count_open))
        _serve(
            uvicorn.Config(
                app,
                host="0.0.0.0",  # noqa: S104 - reachable from the other containers
                port=config.server.port,
                log_config=None,
                access_log=False,
                timeout_graceful_shutdown=round(config.server.drain_seconds),
            ),
            stop,
        )
        refresher.join()


def _serve(settings: uvicorn.Config, stop: Event) -> None:
    server = uvicorn.Server(settings)
    serving = Thread(target=server.run)
    serving.start()
    _LOG.info("api started")
    while serving.is_alive() and not stop.wait(0.2):
        pass
    server.should_exit = True
    serving.join()
    stop.set()  # also when the server ended by itself
    _LOG.info("api stopped")


@contextmanager
def _ticket_system(config: Config) -> Iterator[TicketWebhook | None]:
    """Open the way to the ticket system, if there is one."""
    url = read_optional_secret(config.tickets.url_env)
    if not url:
        yield None
        return
    # Of its own, as the services' token must never reach the ticket system.
    with _client("", config.tickets.timeout_seconds, read_secret(config.tickets.token_env)) as client:
        yield TicketWebhook(client, url)


def run_worker(config: Config, stop: Event) -> None:
    """Work on runs until stop is set, then hand back those in hand."""
    token = read_token(config.internal_api.service_token_env)
    gateway = _client(config.llm_gateway.url, config.llm_gateway.timeout_seconds, token)
    knowledge_base = _client(config.knowledge_base.url, config.knowledge_base.timeout_seconds, token)
    with (
        gateway,
        knowledge_base,
        _database(config) as pool,
        _checkpoints(config) as saver,
        _ticket_system(config) as tickets,
    ):
        runs = PostgresRuns(pool, _run_limits(config))
        knowledge = KnowledgeBase(knowledge_base)
        registry = new_registry()
        services = AgentServices(GatewayModel(gateway), knowledge, knowledge, runs, CountedSteps(runs, registry), stop)
        job = DraftTicket(
            services, saver, DelegationLimits(config.limits.questions, config.limits.rounds, config.limits.earlier_runs)
        )
        work_on_runs = WorkOnRuns(
            CountedQueue(runs, registry),
            job,
            tickets,
            WorkLimits(
                config.worker.hold_seconds,
                config.worker.retry_seconds,
                config.limits.pickups,
                config.tickets.approval_seconds,
                config.database.keep_runs_days,
            ),
        )
        metrics, metrics_thread = start_http_server(config.worker.metrics_port, registry=registry)
        _LOG.info("worker started")
        worker_threads = [
            Thread(target=_work_until_stopped, args=(work_on_runs, config.worker.poll_seconds, stop))
            for _ in range(config.worker.runs_at_once)
        ]
        for worker_thread in worker_threads:
            worker_thread.start()
        for worker_thread in worker_threads:
            worker_thread.join()
        metrics.shutdown()
        metrics.server_close()
        metrics_thread.join()
        _LOG.info("worker stopped")


def _work_until_stopped(work_on_runs: WorkOnRuns, poll_seconds: float, stop: Event) -> None:
    """Work on one run after another until stop is set."""
    while not stop.is_set():
        busy = False
        try:
            busy = work_on_runs.work_on_next()
        except UnavailableError as error:
            _LOG.warning("queue not reached", exc_info=error)
        except Exception:  # noqa: BLE001 - this thread must outlive any one run, whose hold ends by itself
            _LOG.exception("worker thread broke")
        if not busy:
            stop.wait(poll_seconds)
