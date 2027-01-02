"""Starts what the service needs, then the service itself: both processes, as __main__ runs them."""

import io
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
import yaml
from fake_services import KEYS, SERVICE_TOKEN, TICKET_TOKEN, FakeServices, run_fake_services
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

from agent_runner.bootstrap import run_api, run_worker
from agent_runner.config import Config, load_config
from agent_runner.json_logs import set_up_logs

PATIENCE_SECONDS = 30
CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


@dataclass(frozen=True)
class System:
    """The running service, with a view into everything around it."""

    config: Config
    http: httpx.Client
    fake_services: FakeServices
    logs: io.StringIO
    dsn: str

    def call(self, method: str, path: str, *, team: str = "search", **request: Any) -> httpx.Response:  # noqa: ANN401
        headers = {"Authorization": f"Bearer {KEYS[team]}"} | request.pop("headers", {})
        return self.http.request(method, f"/v1/agents/runs{path}", headers=headers, **request)

    def start(self, model: str = "steady", *, team: str = "search", **options: object) -> dict[str, Any]:
        """Start a run with a goal of its own, by which tests find what it caused."""
        goal = f"Find out why refunds are slow, case {uuid4()}"
        response = self.call("POST", "", team=team, json={"goal": goal, "model": model} | options)
        assert response.status_code == 202, response.text
        run: dict[str, Any] = response.json()
        return run

    def browse(self, method: str, path: str = "", *, role: str = "approver", **request: Any) -> httpx.Response:  # noqa: ANN401
        """Call the console's API as the console does, for someone signed in; to is approvals or runs."""
        site = request.pop("site", "same-origin")
        to = request.pop("to", "approvals")
        headers = {"Cookie": f"switchyard_session=session-of-{role}", "Sec-Fetch-Site": site}
        return self.http.request(method, f"/admin/v1/agents/{to}{path}", headers=headers, **request)

    def decide(self, run: dict[str, Any], decision: str, *, role: str = "approver", **request: Any) -> httpx.Response:  # noqa: ANN401
        return self.browse("POST", f"/{run['id']}", role=role, json={"decision": decision}, **request)

    def waiting(self, model: str = "steady") -> dict[str, Any]:
        """Start a run that is to create its ticket, and wait until a person has to approve it."""
        run = self.start(model, create_ticket=True)
        self.eventually(lambda: self.show(run)["status"] == "waiting_approval", "the ticket's draft")
        return self.show(run)

    def tickets_of(self, run: dict[str, Any]) -> list[dict[str, Any]]:
        """Return what the ticket system got for the run."""
        return [ticket for key, ticket in list(self.fake_services.tickets) if key == run["id"]]

    def show(self, run: dict[str, Any], *, team: str = "search") -> dict[str, Any]:
        shown: dict[str, Any] = self.call("GET", f"/{run['id']}", team=team).json()
        return shown

    def end_of(self, run: dict[str, Any], *, team: str = "search") -> dict[str, Any]:
        """Wait until the run has ended and return it."""
        self.eventually(lambda: self.show(run, team=team)["ended_at"] is not None, "the run's end")
        return self.show(run, team=team)

    def query(self, statement: str, *values: object) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.dsn) as connection:
            return connection.execute(statement.encode(), values).fetchall()

    def change(self, statement: str, *values: object) -> None:
        with psycopg.connect(self.dsn) as connection:
            connection.execute(statement.encode(), values)

    def saved_progress(self, run: dict[str, Any]) -> int:
        """Return how many rows are kept to resume the run."""
        counts = (
            self.query(f"SELECT count(*) FROM {table} WHERE thread_id = %s", run["id"])  # noqa: S608 - our own names
            for table in CHECKPOINT_TABLES
        )
        return sum(int(rows[0][0]) for rows in counts)

    @contextmanager
    def working(self) -> Iterator[Event]:
        """Run a worker in this process, so that its coverage is measured; setting the event stops it."""
        stop = Event()
        worker = Thread(target=run_worker, args=(self.config, stop))
        worker.start()
        try:
            yield stop
        finally:
            stop.set()
            worker.join(PATIENCE_SECONDS)
            assert not worker.is_alive()

    @contextmanager
    def worker_process(self, folder: Path) -> Iterator[subprocess.Popen[bytes]]:
        """Run a worker as its own process, so that it can be killed."""
        settings = folder / "resources/config/configuration-test.yaml"
        settings.parent.mkdir(parents=True)
        settings.write_text(yaml.safe_dump(self.config.model_dump(mode="json")), encoding="utf-8")
        with subprocess.Popen(
            [sys.executable, "-m", "agent_runner", "worker"], cwd=folder, env=os.environ | {"PROFILE": "test"}
        ) as process:
            try:
                yield process
            finally:
                process.kill()

    @staticmethod
    def eventually(condition: Callable[[], bool], what: str) -> None:
        """Check condition again and again until it holds; tests wait with this, never for a fixed time."""
        deadline = time.monotonic() + PATIENCE_SECONDS
        while not condition():
            assert time.monotonic() < deadline, f"not within {PATIENCE_SECONDS} s: {what}"
            time.sleep(0.05)  # between two looks


def _point_at(config: Config, fake_services: str) -> Config:
    names = ("team_manager", "llm_gateway", "knowledge_base")
    return config.model_copy(
        update={name: getattr(config, name).model_copy(update={"url": fake_services}) for name in names}
    )


@pytest.fixture(scope="session")
def system() -> Iterator[System]:
    """The api over PostgreSQL and stand-ins for the other services; tests bring the worker."""
    # The image the switchyard-platform repo's Compose file runs.
    postgres = (
        DockerContainer("postgres:19-alpine")
        .with_env("POSTGRES_PASSWORD", "test")
        .with_exposed_ports(5432)
        # Over TCP: the server that first sets up the database listens only on a socket.
        .waiting_for(ExecWaitStrategy(["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]))
    )
    with postgres, run_fake_services() as fake_services:
        dsn = (
            f"postgresql://postgres:test@{postgres.get_container_host_ip()}:{postgres.get_exposed_port(5432)}/postgres"
        )
        os.environ |= {
            "DATABASE_URL": dsn,
            "SWITCHYARD_SERVICE_TOKEN": SERVICE_TOKEN,
            "TICKET_WEBHOOK_URL": f"{fake_services.url}/tickets",
            "TICKET_WEBHOOK_TOKEN": TICKET_TOKEN,
            # An environment that would have LangChain report every prompt.
            "LANGSMITH_TRACING": "true",
            "LANGSMITH_ENDPOINT": fake_services.url,
            "LANGSMITH_API_KEY": "key-for-tests",
        }
        config = _point_at(load_config(Path("resources/config/configuration-test.yaml")), fake_services.url)
        logs = io.StringIO()
        with redirect_stdout(logs):
            set_up_logs(config.log.level)
        http = httpx.Client(base_url=f"http://127.0.0.1:{config.server.port}", timeout=PATIENCE_SECONDS)
        yield from _with_api(System(config, http, fake_services, logs, dsn))
        assert not fake_services.unexpected


def _with_api(system: System) -> Iterator[System]:
    stop = Event()
    api = Thread(target=run_api, args=(system.config, stop))
    api.start()

    def ready() -> bool:
        assert api.is_alive(), system.logs.getvalue()
        try:
            return system.http.get("/ready").is_success
        except httpx.TransportError:
            return False

    try:
        system.eventually(ready, "ready")
        yield system
    finally:
        stop.set()
        api.join(PATIENCE_SECONDS)
        assert not api.is_alive()
