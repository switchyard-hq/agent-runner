"""What a team's earlier runs tell its next one, and what they never tell another team's."""

from collections.abc import Iterator
from typing import Any

import pytest
from conftest import System
from fake_services import PAY


@pytest.fixture(scope="module", autouse=True)
def worker(system: System) -> Iterator[None]:
    with system.working():
        yield


def _finish(system: System, goal: str, *, team: str = "ops", model: str = "steady") -> dict[str, Any]:
    return system.end_of(system.start(model, team=team, goal=goal), team=team)


def _recalled(system: System, goal: str, *, team: str = "ops") -> list[dict[str, Any]]:
    """Run the goal and return what its supervisor was told of earlier runs."""
    _finish(system, goal, team=team)
    earlier: list[dict[str, Any]] = system.fake_services.asked_for(goal, "supervisor")[-1].content["earlier_runs"]
    return earlier


def test_a_run_is_told_of_the_teams_similar_ones(system: System) -> None:
    _finish(system, "Compare the parking permits of both offices")
    _finish(system, "Explain the quarterly fire drill")
    assert _recalled(system, "Which offices still need parking permits?") == [
        {
            "goal": "Compare the parking permits of both offices",
            "ticket": "Speed up refunds",
            "documents": ["refunds.md"],
        }
    ]


def test_a_team_never_recalls_another_teams_runs(system: System) -> None:
    _finish(system, "Plan the zeppelin landing pad", team="search")
    assert _recalled(system, "Plan the zeppelin landing pad", team="ads") == []
    # Its own it does recall.
    assert len(_recalled(system, "Plan the zeppelin landing pad again", team="ads")) == 1


def test_what_was_found_before_is_no_source(system: System) -> None:
    """Files change: a ticket rests on what is found now, so earlier findings go to nobody."""
    _finish(system, "Describe the greenhouse watering")
    goal = "Describe the greenhouse watering in winter"
    assert _recalled(system, goal)
    for asked in system.fake_services.asked_for(goal):
        assert ("earlier_runs" in asked.content) == (asked.agent == "supervisor")
    assert "ten days" not in str(system.fake_services.asked_for(goal, "supervisor")[-1].content)


def test_a_run_without_a_result_is_not_recalled(system: System) -> None:
    _finish(system, "Locate the missing trombone", model="clueless")
    assert _recalled(system, "Locate the missing trombone again") == []


def test_a_deleted_run_is_forgotten(system: System) -> None:
    run = _finish(system, "Catalogue the lighthouse keys")
    assert system.call("DELETE", f"/{run['id']}", team="ops").status_code == 204
    assert _recalled(system, "Catalogue the lighthouse keys anew") == []


def test_what_would_be_refused_today_is_not_recalled(system: System) -> None:
    """The check for sensitive data gets better; what it let pass before is checked again."""
    run = _finish(system, "Review the orchard harvest")
    system.change("UPDATE runs SET goal = %s WHERE id = %s", f"Review the orchard harvest, {PAY}", run["id"])
    recalled = _recalled(system, "Review the orchard harvest once more")
    system.change("DELETE FROM runs WHERE id = %s", run["id"])  # other tests look for pay everywhere
    assert recalled == []


def test_no_more_than_the_likest_runs_are_recalled(system: System) -> None:
    for month in ("May", "June", "July", "August"):
        _finish(system, f"Summarise the ferry timetable of {month}")
    _finish(system, "Summarise the ferry timetable of July")  # the same goal counts once
    recalled = _recalled(system, "Summarise the ferry timetable of July and its delays")
    assert len(recalled) == system.config.limits.earlier_runs
    goals = [earlier["goal"] for earlier in recalled]
    assert goals[0] == "Summarise the ferry timetable of July"
    assert len(set(goals)) == len(goals)
