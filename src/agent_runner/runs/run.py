"""What a run is, and how it can end."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class Status(StrEnum):
    """Where a run is; the last three are final."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Reason(StrEnum):
    """Why a run failed."""

    STEP_LIMIT = "step_limit"
    TOKEN_LIMIT = "token_limit"  # noqa: S105 - not a password
    TIME_LIMIT = "time_limit"
    PICKUP_LIMIT = "pickup_limit"
    BUDGET_EXCEEDED = "budget_exceeded"
    KEY_NOT_ACTIVE = "key_not_active"
    MODEL_REFUSED = "model_refused"
    MALFORMED_REPLY = "malformed_reply"
    NOTHING_FOUND = "nothing_found"
    SENSITIVE_RESULT = "sensitive_result"
    REJECTED = "rejected"
    APPROVAL_EXPIRED = "approval_expired"
    TICKET_REFUSED = "ticket_refused"
    INTERNAL_ERROR = "internal_error"


class Decision(StrEnum):
    """What a person decided about a ticket."""

    APPROVED = "approved"
    REJECTED = "rejected"


class RunFailedError(Exception):
    """The run cannot go on, and trying again would not help."""

    def __init__(self, reason: Reason) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class Requester:
    """The team that starts a run, and the ID of the key it did so with (not a secret)."""

    team_id: UUID
    key_id: UUID


@dataclass(frozen=True, slots=True)
class Source:
    """A place in the team's files that a ticket refers to by its number."""

    id: int
    document: str
    section: str
    quote: str


@dataclass(frozen=True, slots=True)
class Ticket:
    """What a run is for: a drafted ticket."""

    title: str
    body: str
    sources: tuple[Source, ...]


@dataclass(frozen=True, slots=True)
class Approval:
    """A person's say in whether the ticket is created; decision is None until there is one."""

    decide_by: datetime
    decision: Decision | None
    decided_at: datetime | None


@dataclass(frozen=True, slots=True)
class Step:
    """One model call or search. It never holds what was said or found."""

    number: int
    agent: str
    action: str
    tokens: int
    started_at: datetime
    duration_ms: int | None  # None: in work, or its worker died


@dataclass(frozen=True, slots=True)
class EarlierRun:
    """What a team's next run may know of a finished one. Not what it found: files change since."""

    goal: str
    ticket_title: str
    documents: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Run:
    """A run as its team sees it."""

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
    ticket: Ticket | None
    approval: Approval | None
    ticket_url: str | None
    steps: tuple[Step, ...] = ()
