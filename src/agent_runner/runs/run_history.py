"""Past and present runs as a list: a team's own, and every team's for those who approve."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from agent_runner.runs.run import Decision, Reason, Status

_RUNS_PER_PAGE = 50


@dataclass(frozen=True, slots=True)
class ListedRun:
    """A run as a list shows it, without its ticket's text; goal is None once its team has deleted it."""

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


@dataclass(frozen=True, slots=True)
class RunFilter:
    """Which runs to list; before is the last one of the page before."""

    status: Status | None = None
    before: UUID | None = None


@dataclass(frozen=True, slots=True)
class Page:
    """Some runs, the newest first; next_before asks for the next ones, None if there are none."""

    runs: tuple[ListedRun, ...]
    next_before: UUID | None


class StoredRuns(Protocol):
    """Lists runs, the newest first."""

    def list_of_team(self, team_id: UUID, run_filter: RunFilter, limit: int) -> Sequence[ListedRun]:
        """Return the team's runs, without those it deleted."""
        ...

    def list_of_all(self, team_id: UUID | None, run_filter: RunFilter, limit: int) -> Sequence[ListedRun]:
        """Return every team's runs, or one team's, with those it deleted."""
        ...


class RunHistory:
    """The use cases behind both lists."""

    def __init__(self, runs: StoredRuns) -> None:
        self._runs = runs

    def of_team(self, team_id: UUID, run_filter: RunFilter) -> Page:
        """Return a page of the team's own runs."""
        return _page(self._runs.list_of_team(team_id, run_filter, _RUNS_PER_PAGE + 1))

    def of_all(self, team_id: UUID | None, run_filter: RunFilter) -> Page:
        """Return a page of every team's runs, or of one team's. For approvers only."""
        return _page(self._runs.list_of_all(team_id, run_filter, _RUNS_PER_PAGE + 1))


def _page(found: Sequence[ListedRun]) -> Page:
    """Return the page; one run more than fits tells that there is another."""
    runs = tuple(found[:_RUNS_PER_PAGE])
    return Page(runs, runs[-1].id if len(found) > _RUNS_PER_PAGE else None)
