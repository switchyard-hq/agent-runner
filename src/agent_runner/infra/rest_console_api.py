"""The console's routes: what waits for approval, and every team's runs.

They open to a person signed in to the console, and to no key or token.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request
from starlette.responses import JSONResponse

from agent_runner.infra.console_sessions import Person
from agent_runner.infra.rest_api import TicketBody, error_response
from agent_runner.runs.approve_tickets import Approver, ApproveTickets, NoSuchRunError, NotWaitingError
from agent_runner.runs.run import Decision, Reason, Status
from agent_runner.runs.run_history import RunFilter, RunHistory

# Holds the session of a person signed in to the console; team-manager sets it.
_session_cookie = APIKeyCookie(
    name="switchyard_session", auto_error=False, scheme_name="ConsoleSession", description="set by signing in"
)
_ROLES_THAT_DECIDE = {"approver", "admin"}


class Sessions(Protocol):
    """Tells who is signed in to the console."""

    def person_of(self, session: str) -> Person | None:
        """Return who is signed in with session, None if nobody is."""
        ...


class WaitingTicketBody(BaseModel):
    """A ticket that waits, exactly as it would be created, and the goal it came from."""

    model_config = ConfigDict(from_attributes=True)

    run_id: UUID
    team_id: UUID
    goal: str
    ticket: TicketBody
    created_at: datetime
    decide_by: datetime


class ApprovalsBody(BaseModel):
    """The tickets that wait, the oldest first; at most 100."""

    approvals: list[WaitingTicketBody]


class RecordedRunBody(BaseModel):
    """A run of any team, and who decided about its ticket; goal is null once its team has deleted it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    team_id: UUID
    status: Status
    reason: Reason | None
    goal: str | None
    model: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    steps_taken: int
    tokens_used: int
    create_ticket: bool
    decision: Decision | None
    decided_by: str | None
    ticket_url: str | None


class HistoryBody(BaseModel):
    """A page of at most 50 runs, the newest first; send next_before as before to get the next, null if none."""

    model_config = ConfigDict(from_attributes=True)

    runs: list[RecordedRunBody]
    next_before: UUID | None


class Choice(StrEnum):
    """What a person can decide."""

    APPROVE = "approve"
    REJECT = "reject"


class DecisionRequest(BaseModel):
    """The decision."""

    model_config = ConfigDict(extra="forbid")

    decision: Choice


class _RefusedError(Exception):
    """The caller may not do this."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _check_person(request: Request, session: str | None, sessions: Sessions) -> Approver:
    """Return the person signed in, if they may decide."""
    if "Authorization" in request.headers:
        raise _RefusedError(403, "forbidden", "this needs a person: sign in with your own account")
    person = sessions.person_of(session) if session else None
    if person is None:
        raise _RefusedError(401, "unauthorized", "sign in")
    # Members may not even look: goals and tickets come from every team's files.
    if person.role not in _ROLES_THAT_DECIDE:
        raise _RefusedError(403, "forbidden", "only an approver or an admin may do this")
    # The browser sends the cookie by itself, so check that this site sent the request.
    if request.method != "GET" and request.headers.get("Sec-Fetch-Site", "same-origin") not in {"same-origin", "none"}:
        raise _RefusedError(403, "forbidden", "requests from another site are refused")
    return Approver(person.id, person.email)


def add_console_routes(app: FastAPI, tickets: ApproveTickets, history: RunHistory, sessions: Sessions) -> None:
    """Add the routes under /admin/v1/agents/, for approvers and admins."""

    def approver(request: Request, session: Annotated[str | None, Depends(_session_cookie)]) -> Approver:
        """Let in a person who may decide."""
        return _check_person(request, session, sessions)

    @app.exception_handler(_RefusedError)
    def refused(_: Request, error: _RefusedError) -> JSONResponse:
        return error_response(error.status, str(error), error.code)

    @app.exception_handler(NotWaitingError)
    def not_waiting(_: Request, __: NotWaitingError) -> JSONResponse:
        return error_response(409, "the ticket does not wait for a decision any more", "not_waiting")

    @app.exception_handler(NoSuchRunError)
    def no_such_run(_: Request, __: NoSuchRunError) -> JSONResponse:
        return error_response(404, "no such run", "not_found")

    routes = APIRouter(prefix="/admin/v1/agents")

    @routes.get("/approvals", dependencies=[Depends(approver)])
    def list_approvals() -> ApprovalsBody:
        """List the tickets of every team that wait for a decision."""
        return ApprovalsBody(approvals=[WaitingTicketBody.model_validate(ticket) for ticket in tickets.list_waiting()])

    @routes.post("/approvals/{run_id}", status_code=204)
    def decide(run_id: UUID, request: DecisionRequest, person: Annotated[Approver, Depends(approver)]) -> None:
        """Have the ticket created as it was shown, or end the run without it. A decision is final."""
        decision = Decision.APPROVED if request.decision is Choice.APPROVE else Decision.REJECTED
        tickets.decide(run_id, decision, person)

    @routes.get("/runs", dependencies=[Depends(approver)])
    def list_runs(team_id: UUID | None = None, status: Status | None = None, before: UUID | None = None) -> HistoryBody:
        """List the runs of every team, or of one."""
        return HistoryBody.model_validate(history.of_all(team_id, RunFilter(status, before)))

    app.include_router(routes)
