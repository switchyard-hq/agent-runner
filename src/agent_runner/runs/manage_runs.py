"""What a team can do: start a run, look at it, cancel it, delete it."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from agent_runner.runs.run import Requester, Run

_LOG = logging.getLogger(__name__)


class SensitiveGoalError(Exception):
    """The goal holds data that may not be stored or sent to a model; kinds says which, without values."""

    def __init__(self, kinds: Sequence[str]) -> None:
        self.kinds = tuple(kinds)
        super().__init__(f"goal holds {', '.join(self.kinds)}")


class NoTicketSystemError(Exception):
    """Tickets cannot be created: the operator has set no address for them."""


class TooManyRunsError(Exception):
    """The team has as many runs that have not ended as it may have."""


class NotEndedError(Exception):
    """The run has not ended, so it cannot be deleted."""


@dataclass(frozen=True, slots=True)
class NewRun:
    """What a team asks for; the same idempotency key again returns the first run."""

    requester: Requester
    goal: str
    model: str
    idempotency_key: str | None
    create_ticket: bool = False


class TextCheck(Protocol):
    """Knows what is sensitive."""

    def kinds_in(self, text: str) -> list[str]:
        """Return the kinds of sensitive data text holds."""
        ...


class Runs(Protocol):
    """Keeps runs."""

    def add(self, new: NewRun, open_runs_per_team: int) -> Run:
        """Queue a run, or return the one that has its idempotency key; raise TooManyRunsError over the limit."""
        ...

    def find(self, team_id: UUID, run_id: UUID) -> Run | None:
        """Return the team's run with its steps; None if there is none, or it is another team's."""
        ...

    def cancel(self, team_id: UUID, run_id: UUID) -> None:
        """End the team's run unless it has ended already."""
        ...

    def delete(self, team_id: UUID, run_id: UUID) -> bool:
        """Remove the text of the team's run; False if it has none such, NotEndedError while it is open."""
        ...


class ManageRuns:
    """The API's use cases."""

    def __init__(self, runs: Runs, text_check: TextCheck, open_runs_per_team: int, *, creates_tickets: bool) -> None:
        self._runs = runs
        self._text_check = text_check
        self._open_runs_per_team = open_runs_per_team
        self._creates_tickets = creates_tickets

    def start(self, new: NewRun) -> Run:
        """Queue a run, once its goal is known to be harmless."""
        if new.create_ticket and not self._creates_tickets:
            raise NoTicketSystemError
        if kinds := self._text_check.kinds_in(new.goal):
            raise SensitiveGoalError(kinds)
        return self._runs.add(new, self._open_runs_per_team)

    def show(self, team_id: UUID, run_id: UUID) -> Run | None:
        """Return the team's run."""
        return self._runs.find(team_id, run_id)

    def cancel(self, team_id: UUID, run_id: UUID) -> Run | None:
        """End the team's run and return it; its agents stop before their next step."""
        self._runs.cancel(team_id, run_id)
        return self._runs.find(team_id, run_id)

    def delete(self, team_id: UUID, run_id: UUID) -> bool:
        """Remove the run's goal and ticket, which also makes later runs forget it; False if there is none."""
        deleted = self._runs.delete(team_id, run_id)
        if deleted:
            _LOG.info("run deleted", extra={"run_id": str(run_id)})
        return deleted
