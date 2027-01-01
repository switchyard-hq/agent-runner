"""A run outlives the worker that works on it."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import System
from fake_services import HOW_LONG, WHO


@pytest.fixture(autouse=True)
def hanging_model(system: System) -> Iterator[None]:
    """The model named "hanging" does not answer the second researcher until a test says so."""
    system.fake_services.answering.clear()
    yield
    system.fake_services.answering.set()


def _until_half_done(system: System, run: dict[str, Any]) -> None:
    """Wait until one researcher is done and the other waits for the model."""

    def half_done() -> bool:
        asked = system.fake_services.asked_for(run["goal"], "researcher")
        done = [step for step in system.show(run)["steps"] if step["duration_ms"] is not None]
        # The supervisor's one step, and the first researcher's three.
        return any(request.content["question"] == WHO for request in asked) and len(done) == 4

    system.eventually(half_done, "one researcher done, the other waiting")


def _let_go(system: System, run: dict[str, Any]) -> bool:
    lines = system.logs.getvalue().splitlines()
    return any("run cancelled or taken over" in line and run["id"] in line for line in lines)


def _researched(system: System, run: dict[str, Any], question: str) -> int:
    """Return how often a question was started on."""
    asked = system.fake_services.asked_for(run["goal"], "researcher")
    return sum(request.content["question"] == question and request.turn == 1 for request in asked)


def test_a_killed_workers_run_is_finished_by_another(system: System, tmp_path: Path) -> None:
    run = system.start("hanging")
    with system.worker_process(tmp_path) as worker:
        _until_half_done(system, run)
        worker.kill()
        worker.wait()
    assert system.show(run)["status"] == "running"
    system.fake_services.answering.set()
    with system.working():
        ended = system.end_of(run)
    assert (ended["status"], len(ended["ticket"]["sources"])) == ("succeeded", 2)
    # Only what was not finished was done again.
    assert len(system.fake_services.asked_for(run["goal"], "supervisor")) == 1
    assert (_researched(system, run, HOW_LONG), _researched(system, run, WHO)) == (1, 2)
    unfinished = [step for step in ended["steps"] if step["duration_ms"] is None]
    assert [step["agent"] for step in unfinished] == ["researcher"]


def test_a_stopping_worker_hands_its_run_back(system: System) -> None:
    run = system.start("hanging")
    with system.working() as stop:
        _until_half_done(system, run)
        stop.set()
        system.fake_services.answering.set()
    assert system.show(run)["status"] == "queued"
    # Stopping is no fault of the run's, so it does not count against it.
    assert system.query("SELECT pickups FROM runs WHERE id = %s", run["id"]) == [(0,)]
    with system.working():
        assert system.end_of(run)["status"] == "succeeded"


def test_a_worker_that_wakes_up_late_changes_nothing(system: System) -> None:
    run = system.start("hanging")
    with system.working():
        _until_half_done(system, run)
        # As if this worker had been silent for too long: the run is anyone's.
        system.change("UPDATE runs SET holder = gen_random_uuid(), held_until = now() WHERE id = %s", run["id"])
        system.eventually(lambda: _researched(system, run, WHO) == 2, "a second pickup")
        system.fake_services.answering.set()
        ended = system.end_of(run)
    assert ended["status"] == "succeeded"
    assert len(system.fake_services.asked_for(run["goal"], "writer")) == 1
    assert system.saved_progress(run) == 0


def test_a_run_ends_when_its_time_is_up(system: System) -> None:
    run = system.start("hanging")
    with system.working():
        _until_half_done(system, run)
        system.change("UPDATE runs SET started_at = now() - interval '1 hour' WHERE id = %s", run["id"])
        system.fake_services.answering.set()
        ended = system.end_of(run)
    assert (ended["status"], ended["reason"]) == ("failed", "time_limit")


@pytest.mark.parametrize("worker_stops_too", [False, True])
def test_a_run_cancelled_in_work_stops_and_leaves_nothing(system: System, *, worker_stops_too: bool) -> None:
    run = system.start("hanging")
    with system.working() as stop:
        _until_half_done(system, run)
        assert system.call("POST", f"/{run['id']}/cancel").json()["status"] == "cancelled"
        if worker_stops_too:
            stop.set()
        system.fake_services.answering.set()
        system.eventually(lambda: _let_go(system, run), "the worker letting go")
    ended = system.show(run)
    assert (ended["status"], ended["ticket"]) == ("cancelled", None)
    assert not system.fake_services.asked_for(run["goal"], "writer")
    assert system.saved_progress(run) == 0
