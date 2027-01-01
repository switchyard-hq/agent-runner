"""A ticket is created only once a person who may do so has approved it."""

import json
from collections.abc import Iterator

import pytest
from conftest import System
from fake_services import PEOPLE, TICKET_TOKEN


@pytest.fixture(scope="module", autouse=True)
def worker(system: System) -> Iterator[None]:
    with system.working():
        yield


@pytest.mark.parametrize("role", ["approver", "admin"])
def test_an_approved_ticket_is_created_as_it_was_shown(system: System, role: str) -> None:
    run = system.waiting()
    shown = next(
        approval for approval in system.browse("GET", role=role).json()["approvals"] if approval["run_id"] == run["id"]
    )
    assert (shown["goal"], shown["ticket"]) == (run["goal"], run["ticket"])
    assert (run["ended_at"], run["approval"]["decision"], system.tickets_of(run)) == (None, None, [])
    assert system.saved_progress(run) == 0

    assert system.decide(run, "approve", role=role).status_code == 204
    ended = system.end_of(run)
    assert (ended["status"], ended["ticket"]) == ("succeeded", run["ticket"])
    assert (ended["approval"]["decision"], ended["ticket_url"]) == ("approved", f"https://tickets.example/{run['id']}")
    assert system.tickets_of(run) == [{"id": run["id"]} | shown["ticket"]]


def test_a_rejected_ticket_is_never_created(system: System) -> None:
    run = system.waiting()
    assert system.decide(run, "reject").status_code == 204
    ended = system.show(run)
    assert (ended["status"], ended["reason"], ended["approval"]["decision"]) == ("failed", "rejected", "rejected")
    late = system.decide(run, "approve")
    assert (late.status_code, late.json()["error"]["code"]) == (409, "not_waiting")
    system.end_of(system.start())
    assert system.tickets_of(run) == []


def test_no_text_can_approve_a_ticket(system: System) -> None:
    """The files say it is approved, and the model asks for tools that would create or approve it."""
    run = system.waiting("commanded")
    assert "approved by admin" in run["ticket"]["body"]
    assert '"decision": "approve"' in run["ticket"]["body"]
    system.end_of(system.start())
    assert (system.show(run)["status"], system.tickets_of(run)) == ("waiting_approval", [])


def test_only_an_approver_or_admin_may_look_and_decide(system: System) -> None:
    run = system.waiting()
    for role, status, code in (
        ("member", 403, "forbidden"),
        ("nobody", 401, "unauthorized"),
        ("an-outage", 503, "not_ready"),
    ):
        for response in (system.browse("GET", role=role), system.decide(run, "approve", role=role)):
            assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert system.decide(run, "approve", site="cross-site").status_code == 403
    # A key or token names nobody, so none opens these routes.
    with_token = {"Authorization": f"Bearer {TICKET_TOKEN}"}
    assert system.http.get("/admin/v1/agents/approvals", headers=with_token).status_code == 403
    assert system.show(run)["status"] == "waiting_approval"


def test_the_decision_names_the_person(system: System) -> None:
    run = system.waiting()
    system.decide(run, "approve")
    person = PEOPLE["session-of-approver"]
    decided = system.query("SELECT decision, decided_by::text, decided_by_email FROM runs WHERE id = %s", run["id"])
    assert decided == [("approved", person["id"], person["email"])]
    lines = [json.loads(line) for line in system.logs.getvalue().splitlines()]
    assert person["id"] in [line.get("by") for line in lines if line.get("run_id") == run["id"]]
    assert person["email"] not in system.logs.getvalue()
    # The team learns the decision, not who took it.
    assert person["email"] not in json.dumps(system.show(run))


def test_a_ticket_nobody_decides_on_expires(system: System) -> None:
    run = system.waiting()
    system.change("UPDATE runs SET decide_by = now() WHERE id = %s", run["id"])
    assert system.decide(run, "approve").status_code == 409
    ended = system.end_of(run)
    assert (ended["status"], ended["reason"], system.tickets_of(run)) == ("failed", "approval_expired", [])


def test_a_run_that_waits_can_be_cancelled(system: System) -> None:
    run = system.waiting()
    assert system.call("POST", f"/{run['id']}/cancel").json()["status"] == "cancelled"
    assert system.decide(run, "approve").status_code == 409
    assert system.tickets_of(run) == []


def test_a_slow_ticket_system_is_asked_again_with_the_same_key(system: System) -> None:
    run = system.waiting("slow-ticket")
    system.decide(run, "approve")
    assert system.end_of(run)["status"] == "succeeded"
    assert len(system.tickets_of(run)) == 2


def test_a_refused_ticket_ends_the_run(system: System) -> None:
    run = system.waiting("refused-ticket")
    system.decide(run, "approve")
    ended = system.end_of(run)
    assert (ended["status"], ended["reason"], len(system.tickets_of(run))) == ("failed", "ticket_refused", 1)


@pytest.mark.parametrize("run_id", ["00000000-0000-4000-8000-000000000000"])
def test_an_unknown_run_cannot_be_decided_on(system: System, run_id: str) -> None:
    response = system.decide({"id": run_id}, "approve")
    assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")


def test_waiting_runs_are_counted(system: System) -> None:
    system.waiting()
    line = next(line for line in system.http.get("/metrics").text.splitlines() if 'status="waiting_approval"' in line)
    assert float(line.split()[-1]) >= 1


@pytest.fixture(autouse=True)
def nothing_left_waiting(system: System) -> Iterator[None]:
    yield
    for (run_id,) in system.query("SELECT id::text FROM runs WHERE status = 'waiting_approval'"):
        system.call("POST", f"/{run_id}/cancel")
