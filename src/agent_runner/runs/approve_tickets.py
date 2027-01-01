"""What a person can do: look at the tickets that wait for a decision, and decide."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from agent_runner.runs.run import Decision, Ticket

_LOG = logging.getLogger(__name__)
# More would not fit a page anyone reads; the next ones follow once these are decided.
_MOST_TICKETS_LISTED = 100


class NotWaitingError(Exception):
    """The run does not wait for a decision: it was decided, has expired or was cancelled."""


class NoSuchRunError(Exception):
    """There is no run with this ID."""


@dataclass(frozen=True, slots=True)
class Approver:
    """The person who decides."""

    id: UUID
    email: str


@dataclass(frozen=True, slots=True)
class WaitingTicket:
    """A ticket to decide on, exactly as it would be created."""

    run_id: UUID
    team_id: UUID
    goal: str
    ticket: Ticket
    created_at: datetime
    decide_by: datetime


class WaitingTickets(Protocol):
    """Keeps the tickets that wait for a decision."""

    def list_waiting(self, limit: int) -> Sequence[WaitingTicket]:
        """Return them, the oldest first."""
        ...

    def decide(self, run_id: UUID, decision: Decision, approver: Approver) -> None:
        """Record the decision; raise NotWaitingError or NoSuchRunError if there is none to take."""
        ...


class ApproveTickets:
    """The approvers' use cases. Only a person's request leads here, never an agent."""

    def __init__(self, tickets: WaitingTickets) -> None:
        self._tickets = tickets

    def list_waiting(self) -> Sequence[WaitingTicket]:
        """Return the tickets that wait, the oldest first."""
        return self._tickets.list_waiting(_MOST_TICKETS_LISTED)

    def decide(self, run_id: UUID, decision: Decision, approver: Approver) -> None:
        """Have the ticket created, or end the run."""
        self._tickets.decide(run_id, decision, approver)
        _LOG.info("ticket decided on", extra={"run_id": str(run_id), "decision": decision, "by": str(approver.id)})
