"""The HTTP API. Errors have OpenAI's shape, like the gateway's."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from time import perf_counter
from typing import Annotated, Any, Protocol
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from agent_runner.runs.history import Page, Wanted
from agent_runner.runs.manage import (
    NewRun,
    NotEndedError,
    NoTicketSystemError,
    SensitiveGoalError,
    TooManyRunsError,
)
from agent_runner.runs.run import Decision, Reason, Requester, Run, Status
from agent_runner.unavailable import UnavailableError

_LOG = logging.getLogger(__name__)
_RETRY_AFTER_SECONDS = "5"


class Manager(Protocol):
    """The use cases behind the run routes."""

    def start(self, new: NewRun) -> Run:
        """Queue a run."""
        ...

    def show(self, team_id: UUID, run_id: UUID) -> Run | None:
        """Return the team's run."""
        ...

    def cancel(self, team_id: UUID, run_id: UUID) -> Run | None:
        """End the team's run and return it."""
        ...

    def delete(self, team_id: UUID, run_id: UUID) -> bool:
        """Remove the text of the team's run; False if it has none such."""
        ...


class History(Protocol):
    """Lists a team's runs."""

    def of_team(self, team_id: UUID, wanted: Wanted) -> Page:
        """Return a page of them, the newest first."""
        ...


class Keys(Protocol):
    """Tells which team calls."""

    @property
    def loaded(self) -> bool:
        """Whether keys can be told apart yet."""
        ...

    def requester_with(self, key: str) -> Requester | None:
        """Return who holds the key, None if it is not valid."""
        ...


class RequestObserver(Protocol):
    """Is told about every request, for metrics."""

    def request_started(self) -> None:
        """Hear that a request came in."""
        ...

    def request_finished(self, route: str, method: str, status: int, seconds: float) -> None:
        """Hear how it ended; route is a pattern, never the path itself."""
        ...


class StartRequest(BaseModel):
    """What the agents are to do."""

    model_config = ConfigDict(extra="forbid")

    goal: Annotated[str, Field(min_length=1, max_length=4000, pattern=r"\S", description="what to research")]
    model: Annotated[
        str | None, Field(min_length=1, max_length=200, description="a model or alias; default: smart")
    ] = None
    create_ticket: Annotated[
        bool, Field(description="create the ticket in the ticket system, once a person has approved it")
    ] = False


class _Shown(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SourceBody(_Shown):
    """A checked source: the quote stands in the document."""

    id: int
    document: str
    section: str
    quote: str


class TicketBody(_Shown):
    """The drafted ticket. The body is Markdown."""

    title: str
    body: str
    sources: list[SourceBody]


class ApprovalBody(_Shown):
    """A person's say; decision is null while it is awaited, and when it did not come by decide_by."""

    decide_by: datetime
    decision: Decision | None
    decided_at: datetime | None


class StepBody(_Shown):
    """One model call or search; duration_ms is null while it is in work, and if its worker died."""

    number: int
    agent: str
    action: str
    tokens: int
    started_at: datetime
    duration_ms: int | None


class RunBody(_Shown):
    """A run: its state, what it used, each step, and the ticket once it is drafted.

    approval is null until the ticket waits for a person; ticket_url is where it was created, if known.
    """

    id: UUID
    status: Status
    reason: Reason | None
    goal: str
    model: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    steps_taken: int
    tokens_used: int
    create_ticket: bool
    ticket: TicketBody | None
    approval: ApprovalBody | None
    ticket_url: str | None
    steps: list[StepBody]


class ListedRunBody(_Shown):
    """A run in a list; ask for the run itself to get its ticket and steps."""

    id: UUID
    status: Status
    reason: Reason | None
    goal: str
    model: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    steps_taken: int
    tokens_used: int
    create_ticket: bool
    ticket_url: str | None


class RunsBody(_Shown):
    """A page of at most 50 runs, the newest first; send next_before as before to get the next, null if none."""

    runs: list[ListedRunBody]
    next_before: UUID | None


class StatusBody(BaseModel):
    """The answer of the health routes."""

    status: str


class ErrorDetail(BaseModel):
    """What went wrong, in OpenAI's words."""

    message: str
    type: str
    code: str


class ErrorBody(BaseModel):
    """Every error's answer."""

    error: ErrorDetail


class _InvalidKeyError(Exception):
    """The request carries no valid team key."""


class _NoSuchRunError(Exception):
    """The team has no run with this ID."""


_bearer = HTTPBearer(auto_error=False, description="a team's API key")

# "default" also keeps FastAPI from describing a 422, which is never sent.
_ERRORS: dict[int | str, dict[str, Any]] = {"default": {"model": ErrorBody, "description": "Any error"}}


def create_app(
    manager: Manager, history: History, keys: Keys, default_model: str, checks: Sequence[Callable[[], None]]
) -> FastAPI:
    """Return the API; checks raise UnavailableError while something it needs is down."""
    app = FastAPI(title="Switchyard agent runner", version="1", redoc_url=None, responses=_ERRORS)
    _add_error_handlers(app)
    _add_run_error_handlers(app)
    _add_run_routes(app, manager, history, keys, default_model)

    @app.get("/health")
    def health() -> StatusBody:
        """Say that the process runs."""
        return StatusBody(status="ok")

    @app.get("/ready")
    def ready() -> StatusBody:
        """Say that runs can be started."""
        if not keys.loaded:
            raise UnavailableError
        for check in checks:
            check()
        return StatusBody(status="ready")

    return app


def _add_run_routes(app: FastAPI, manager: Manager, history: History, keys: Keys, default_model: str) -> None:
    def key_holder(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]) -> Requester:
        if not keys.loaded:
            raise UnavailableError
        requester = keys.requester_with(credentials.credentials if credentials else "")
        if requester is None:
            raise _InvalidKeyError
        return requester

    @app.post("/v1/agents/runs", status_code=202)
    def start(
        request: StartRequest,
        requester: Annotated[Requester, Depends(key_holder)],
        idempotency_key: Annotated[
            str | None, Header(min_length=1, max_length=200, description="the same one again returns the first run")
        ] = None,
    ) -> RunBody:
        """Have agents research a goal in the team's files and draft a ticket. Look at the run until it has ended."""
        run = manager.start(
            NewRun(requester, request.goal, request.model or default_model, idempotency_key, request.create_ticket)
        )
        return RunBody.model_validate(run)

    @app.get("/v1/agents/runs")
    def list_runs(
        requester: Annotated[Requester, Depends(key_holder)], status: Status | None = None, before: UUID | None = None
    ) -> RunsBody:
        """List the team's runs."""
        return RunsBody.model_validate(history.of_team(requester.team_id, Wanted(status, before)))

    @app.get("/v1/agents/runs/{run_id}")
    def show(run_id: UUID, requester: Annotated[Requester, Depends(key_holder)]) -> RunBody:
        """Return a run of the team, with its steps so far."""
        return _found(manager.show(requester.team_id, run_id))

    @app.post("/v1/agents/runs/{run_id}/cancel")
    def cancel(run_id: UUID, requester: Annotated[Requester, Depends(key_holder)]) -> RunBody:
        """End a run of the team; its agents take no further step.

        A run that has ended, or whose ticket is approved, stays as it is.
        """
        return _found(manager.cancel(requester.team_id, run_id))

    @app.delete("/v1/agents/runs/{run_id}", status_code=204)
    def delete(run_id: UUID, requester: Annotated[Requester, Depends(key_holder)]) -> None:
        """Delete the goal and the ticket of a run that has ended; the team's later runs do not know of it.

        What it used stays on record, and who decided about its ticket.
        """
        if not manager.delete(requester.team_id, run_id):
            raise _NoSuchRunError


def _found(run: Run | None) -> RunBody:
    if run is None:
        raise _NoSuchRunError
    return RunBody.model_validate(run)


def add_metrics(app: FastAPI, observer: RequestObserver, registry: CollectorRegistry) -> None:
    """Tell observer about every request, and add the route Prometheus reads."""

    @app.middleware("http")
    async def observe(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        started = perf_counter()
        observer.request_started()
        status = 500  # what an unexpected error becomes further out
        try:
            response = await call_next(request)
            status = response.status_code
        finally:
            route = getattr(request.scope.get("route"), "path", "unmatched")
            observer.request_finished(route, request.method, status, perf_counter() - started)
        return response

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


def error_response(status: int, message: str, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    """Return an error in OpenAI's shape."""
    kind = "server_error" if status >= 500 else "invalid_request_error"  # noqa: PLR2004 - HTTP's own number
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status, headers)


def _add_error_handlers(app: FastAPI) -> None:
    """Map errors to answers that never repeat what was sent or stored."""

    @app.exception_handler(RequestValidationError)
    def invalid(_: Request, error: RequestValidationError) -> Response:
        fields = sorted({".".join(str(part) for part in e["loc"][1:]) or "body" for e in error.errors()})
        return error_response(400, f"invalid: {', '.join(fields)}", "invalid_request")

    @app.exception_handler(_InvalidKeyError)
    def invalid_key(_: Request, __: _InvalidKeyError) -> Response:
        return error_response(401, "a valid API key is required", "invalid_api_key", {"WWW-Authenticate": "Bearer"})

    @app.exception_handler(HTTPException)
    def http(_: Request, error: HTTPException) -> Response:
        code = "not_found" if error.status_code == 404 else "invalid_request"  # noqa: PLR2004 - HTTP's own number
        return error_response(error.status_code, str(error.detail), code)

    @app.exception_handler(UnavailableError)
    def unavailable(_: Request, error: UnavailableError) -> Response:
        _LOG.warning("dependency unavailable", exc_info=error)
        message = "the agent runner is not available now"
        return error_response(503, message, "not_ready", {"Retry-After": _RETRY_AFTER_SECONDS})

    @app.exception_handler(Exception)
    def unexpected(_: Request, __: Exception) -> Response:
        return error_response(500, "internal error", "internal_error")


def _add_run_error_handlers(app: FastAPI) -> None:
    """Map what can go wrong with a run's own request."""

    @app.exception_handler(SensitiveGoalError)
    def sensitive(_: Request, error: SensitiveGoalError) -> Response:
        return error_response(
            400, f"the goal holds sensitive data, leave it out: {', '.join(error.kinds)}", "sensitive_goal"
        )

    @app.exception_handler(NoTicketSystemError)
    def no_ticket_system(_: Request, __: NoTicketSystemError) -> Response:
        return error_response(400, "tickets cannot be created: no ticket system is set up", "no_ticket_system")

    @app.exception_handler(TooManyRunsError)
    def too_many(_: Request, __: TooManyRunsError) -> Response:
        message = "the team has too many runs that have not ended"
        return error_response(429, message, "too_many_runs", {"Retry-After": _RETRY_AFTER_SECONDS})

    @app.exception_handler(NotEndedError)
    def not_ended(_: Request, __: NotEndedError) -> Response:
        return error_response(409, "the run has not ended: cancel it first", "not_ended")

    @app.exception_handler(_NoSuchRunError)
    def no_such_run(_: Request, __: _NoSuchRunError) -> Response:
        return error_response(404, "no such run", "not_found")
