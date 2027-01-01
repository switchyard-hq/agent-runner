"""What a team may do with its runs. No worker runs here, so that runs stay queued."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from conftest import System
from fake_services import EXPIRED_KEY, PAY


@pytest.fixture(autouse=True)
def no_open_runs(system: System) -> Iterator[None]:
    yield
    for run_id, team in system.query("SELECT id, team_id FROM runs WHERE ended_at IS NULL"):
        assert team
        for name in ("search", "ads"):
            system.call("POST", f"/{run_id}/cancel", team=name)


def test_the_same_idempotency_key_starts_one_run_per_team(system: System) -> None:
    def start(team: str) -> str:
        headers = {"Idempotency-Key": "refunds-1"}
        response = system.call("POST", "", team=team, json={"goal": "Why?"}, headers=headers)
        return str(response.json()["id"])

    assert start("search") == start("search") != start("ads")


def test_a_goal_with_pay_is_refused_and_kept_nowhere(system: System) -> None:
    response = system.call("POST", "", json={"goal": f"Why does Omar get {PAY}?"})
    assert (response.status_code, response.json()["error"]) == (
        400,
        {
            "message": "the goal holds sensitive data, leave it out: pay",
            "type": "invalid_request_error",
            "code": "sensitive_goal",
        },
    )
    assert system.query("SELECT count(*) FROM runs WHERE goal LIKE %s", f"%{PAY}%") == [(0,)]
    assert PAY not in system.logs.getvalue()


def test_a_goal_that_cannot_be_checked_starts_nothing(system: System) -> None:
    response = system.call("POST", "", json={"goal": "outage"})
    assert (response.status_code, response.json()["error"]["code"]) == (503, "not_ready")
    assert system.query("SELECT count(*) FROM runs WHERE goal = 'outage'") == [(0,)]


def test_a_team_cannot_fill_the_queue(system: System) -> None:
    runs = [system.start() for _ in range(system.config.limits.open_runs_per_team)]
    refused = system.call("POST", "", json={"goal": "One more"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (429, "too_many_runs")
    assert system.start(team="ads")["status"] == "queued"
    system.call("POST", f"/{runs[0]['id']}/cancel")
    assert system.start()["status"] == "queued"


def test_a_cancelled_run_is_never_worked_on(system: System) -> None:
    run = system.start()
    cancelled = system.call("POST", f"/{run['id']}/cancel").json()
    assert (cancelled["status"], cancelled["ended_at"] is not None) == ("cancelled", True)
    assert system.call("POST", f"/{run['id']}/cancel").json() == cancelled
    with system.working():
        system.end_of(system.start())
    assert not system.fake_services.asked_for(run["goal"])


@pytest.mark.parametrize(("method", "action"), [("GET", ""), ("POST", "/cancel")])
def test_another_teams_run_does_not_exist(system: System, method: str, action: str) -> None:
    run = system.start()
    for run_id in (run["id"], uuid4()):
        response = system.call(method, f"/{run_id}{action}", team="ads")
        assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")
    assert system.show(run)["status"] == "queued"


@pytest.mark.parametrize("authorization", ["", "Bearer unknown", f"Bearer {EXPIRED_KEY}"])
def test_a_valid_key_is_required(system: System, authorization: str) -> None:
    response = system.call("POST", "", json={"goal": "Why?"}, headers={"Authorization": authorization})
    assert (response.status_code, response.json()["error"]["code"]) == (401, "invalid_api_key")


@pytest.mark.parametrize("body", [{}, {"goal": ""}, {"goal": " "}, {"goal": "x" * 4001}, {"goal": "Why?", "team": "a"}])
def test_a_wrong_request_is_refused(system: System, body: dict[str, str]) -> None:
    response = system.call("POST", "", json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "invalid_request")


def test_the_api_reports_its_health_and_the_queue(system: System) -> None:
    system.start()
    assert system.http.get("/health").json() == {"status": "ok"}
    assert 'switchyard_agent_open_runs{status="queued"} 1.0' in system.http.get("/metrics").text
    assert system.http.get("/nowhere").json()["error"]["code"] == "not_found"
    response = system.http.delete("/health")
    assert (response.status_code, response.json()["error"]["code"]) == (405, "method_not_allowed")
    assert "GET" in response.headers["Allow"]
