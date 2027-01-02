"""The list of runs: a team's own through its key, every team's for approvers, and deleting one."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from conftest import System
from fake_services import PEOPLE


@pytest.fixture(scope="module", autouse=True)
def worker(system: System) -> Iterator[None]:
    with system.working():
        yield


def _listed(system: System, team: str = "search", **query: str) -> dict[str, Any]:
    response = system.call("GET", "", team=team, params=query)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


def _history(system: System, role: str = "approver", **query: str) -> list[dict[str, Any]]:
    response = system.browse("GET", role=role, to="runs", params=query)
    assert response.status_code == 200, response.text
    runs: list[dict[str, Any]] = response.json()["runs"]
    return runs


def test_a_team_lists_its_own_runs_the_newest_first(system: System) -> None:
    first, second = (system.end_of(system.start()) for _ in range(2))
    theirs = system.end_of(system.start(team="ads"), team="ads")
    runs = _listed(system)["runs"]
    assert [run["id"] for run in runs[:2]] == [second["id"], first["id"]]
    assert theirs["id"] not in [run["id"] for run in runs]
    assert runs[0] == {name: second[name] for name in runs[0]}
    assert not {"ticket", "steps"} & set(runs[0])


def test_a_long_list_comes_in_pages(system: System) -> None:
    goal = f"goal of a long list {uuid4()}"
    system.change(
        """
        INSERT INTO runs (id, team_id, key_id, goal, model, status, ended_at, created_at)
        SELECT gen_random_uuid(), team_id, key_id, %s, 'steady', 'cancelled', now(), now() - interval '1 day'
        FROM (SELECT team_id, key_id FROM runs LIMIT 1), generate_series(1, 120)
        """,
        goal,
    )
    seen: list[str] = []
    page: dict[str, Any] = {"runs": [], "next_before": None}
    while not seen or page["next_before"]:
        query = {"before": page["next_before"]} if page["next_before"] else {}
        page = system.browse("GET", to="runs", params=query | {"status": "cancelled"}).json()
        assert len(page["runs"]) <= 50
        seen += [run["id"] for run in page["runs"] if run["goal"] == goal]
    assert len(seen) == len(set(seen)) == 120
    system.change("DELETE FROM runs WHERE goal = %s", goal)


def test_runs_are_picked_by_status(system: System) -> None:
    failed = system.end_of(system.start("clueless"))
    system.end_of(system.start())
    runs = _listed(system, status="failed")["runs"]
    assert runs[0]["id"] == failed["id"]
    assert {run["status"] for run in runs} == {"failed"}
    assert system.call("GET", "", params={"status": "lost"}).status_code == 400


def test_approvers_see_every_teams_runs_and_who_decided(system: System) -> None:
    theirs = system.end_of(system.start(team="ads"), team="ads")
    decided = system.waiting()
    system.decide(decided, "reject")
    runs = {run["id"]: run for run in _history(system)}
    assert runs[theirs["id"]]["team_id"] != runs[decided["id"]]["team_id"]
    shown = runs[decided["id"]]
    assert (shown["reason"], shown["decision"]) == ("rejected", "rejected")
    assert shown["decided_by"] == PEOPLE["session-of-approver"]["email"]
    only_theirs = _history(system, team_id=runs[theirs["id"]]["team_id"])
    assert {run["team_id"] for run in only_theirs} == {runs[theirs["id"]]["team_id"]}


def test_only_an_approver_or_admin_may_see_the_history(system: System) -> None:
    assert _history(system, "admin")
    assert system.browse("GET", role="member", to="runs").status_code == 403
    assert system.browse("GET", role="nobody", to="runs").status_code == 401
    # Neither a team's key nor the admin token is a person.
    with_key = system.http.get("/admin/v1/agents/runs", headers={"Authorization": "Bearer any"})
    assert with_key.status_code == 403


def test_deleting_a_run_removes_its_text_and_keeps_the_decision(system: System) -> None:
    run = system.waiting()
    system.decide(run, "approve")
    system.end_of(run)
    assert system.call("DELETE", f"/{run['id']}").status_code == 204
    assert system.call("GET", f"/{run['id']}").status_code == 404
    assert system.call("DELETE", f"/{run['id']}").status_code == 404
    assert run["id"] not in [listed["id"] for listed in _listed(system)["runs"]]
    kept = next(listed for listed in _history(system) if listed["id"] == run["id"])
    assert (kept["goal"], kept["decision"]) == (None, "approved")
    assert system.query("SELECT goal, ticket FROM runs WHERE id = %s", run["id"]) == [("", None)]


def test_a_run_older_than_the_limit_is_deleted_and_its_decision_kept(system: System) -> None:
    old, recent = system.waiting(), system.waiting()
    keep_days = system.config.database.keep_runs_days
    for run, age_days in ((old, keep_days + 1), (recent, keep_days - 1)):
        system.decide(run, "approve")
        system.end_of(run)
        system.change("UPDATE runs SET ended_at = now() - make_interval(days => %s) WHERE id = %s", age_days, run["id"])
    system.eventually(lambda: system.call("GET", f"/{old['id']}").status_code == 404, "the old run's deletion")
    assert system.query("SELECT goal, ticket, decision FROM runs WHERE id = %s", old["id"]) == [("", None, "approved")]
    assert system.show(recent)["goal"] == recent["goal"]


def test_a_deleted_runs_idempotency_key_can_be_used_again(system: System) -> None:
    again = {"Idempotency-Key": str(uuid4())}
    body = {"goal": "Find out why refunds are slow", "model": "steady"}
    first = system.end_of(system.call("POST", "", json=body, headers=again).json())
    system.call("DELETE", f"/{first['id']}")
    second = system.call("POST", "", json=body, headers=again)
    assert second.status_code == 202
    assert system.end_of(second.json())["id"] != first["id"]


def test_only_its_team_can_delete_a_run_and_only_once_it_has_ended(system: System) -> None:
    run = system.waiting()
    open_run = system.call("DELETE", f"/{run['id']}")
    assert (open_run.status_code, open_run.json()["error"]["code"]) == (409, "not_ended")
    system.call("POST", f"/{run['id']}/cancel")
    assert system.call("DELETE", f"/{run['id']}", team="ads").status_code == 404
    assert system.show(run)["status"] == "cancelled"
