"""The settings file, resources/config/configuration-<profile>.yaml, and the secrets it names."""

import os
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

_SHORTEST_TOKEN = 32

Seconds = Annotated[float, Field(gt=0)]
Count = Annotated[int, Field(gt=0)]


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Log(_Settings):
    """How much is logged."""

    level: Literal["debug", "info", "warning", "error"]


class Server(_Settings):
    """The HTTP server."""

    port: Annotated[int, Field(gt=0, lt=65536)]
    drain_seconds: Seconds


class Worker(_Settings):
    """The process that works on runs."""

    metrics_port: Annotated[int, Field(gt=0, lt=65536)]
    runs_at_once: Count
    poll_seconds: Seconds
    hold_seconds: Seconds
    retry_seconds: Seconds


class InternalApi(_Settings):
    """How Switchyard's services know each other: one token."""

    service_token_env: str


class Database(_Settings):
    """Where runs are kept, and for how long once they have ended."""

    dsn_env: str
    max_connections: Annotated[int, Field(gt=1)]
    keep_runs_days: Count


class TeamManager(_Settings):
    """Which key belongs to which team."""

    url: str
    refresh_seconds: Seconds
    timeout_seconds: Seconds


class LlmGateway(_Settings):
    """Where models are asked."""

    url: str
    default_model: str
    timeout_seconds: Seconds


class KnowledgeBase(_Settings):
    """Where the team's files are searched and texts are checked."""

    url: str
    timeout_seconds: Seconds


class Tickets(_Settings):
    """Where approved tickets are created. Without an address no run may ask for that."""

    url_env: str
    token_env: str
    timeout_seconds: Seconds
    approval_seconds: Seconds


class Limits(_Settings):
    """What a team and one run may use."""

    open_runs_per_team: Count
    steps: Count
    tokens: Count
    seconds: Seconds
    pickups: Count
    questions: Count
    rounds: Count
    earlier_runs: Annotated[int, Field(ge=0)]


class Config(_Settings):
    """Every setting of both processes."""

    log: Log
    server: Server
    worker: Worker
    internal_api: InternalApi
    database: Database
    team_manager: TeamManager
    llm_gateway: LlmGateway
    knowledge_base: KnowledgeBase
    tickets: Tickets
    limits: Limits


def load_config(path: Path) -> Config:
    """Read and check a settings file."""
    return Config.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def read_optional_secret(name: str) -> str:
    """Return the secret in the variable called name, or in the file <name>_FILE points at; empty if not set."""
    if path := os.environ.get(f"{name}_FILE"):
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get(name, "")


def read_secret(name: str) -> str:
    """Return the secret, refusing to go on without it."""
    value = read_optional_secret(name)
    if not value:
        message = f"secret {name} is not set"
        raise ValueError(message)
    return value


def read_token(name: str) -> str:
    """Return the services' token, refusing one that could be guessed."""
    token = read_secret(name)
    if len(token) < _SHORTEST_TOKEN:
        message = f"secret {name} is shorter than {_SHORTEST_TOKEN} characters"
        raise ValueError(message)
    return token
