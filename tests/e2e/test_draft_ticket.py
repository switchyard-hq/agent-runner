"""What becomes of a goal: a ticket with checked sources, or a plain reason why not."""

import json
from collections.abc import Iterator

import pytest
from conftest import System
from fake_services import HOW_LONG, KEY_IDS, PAY, WHICH_BANK, WHO


@pytest.fixture(scope="module", autouse=True)
def worker(system: System) -> Iterator[None]:
    with system.working():
        yield


def test_a_goal_becomes_a_ticket_with_its_sources(system: System) -> None:
    run = system.start()
    assert (run["status"], run["ticket"], run["steps"]) == ("queued", None, [])
    ended = system.end_of(run)
    assert (ended["status"], ended["reason"]) == ("succeeded", None)
    # Each finding numbered its own source 2; the ticket counts through.
    assert ended["ticket"] == {
        "title": "Speed up refunds",
        "body": "Refunds take ten days [1]. The finance lead approves refunds [2]. See also.",
        "sources": [
            {
                "id": 1,
                "document": "refunds.md",
                "section": "Refunds",
                "quote": "ten days, as the bank is asked by hand",
            },
            {
                "id": 2,
                "document": "refunds.md",
                "section": "Refunds",
                "quote": "the finance lead approves each refund",
            },
        ],
    }


def test_every_step_is_shown_without_what_was_said(system: System) -> None:
    ended = system.end_of(system.start())
    taken = sorted((step["agent"], step["action"], step["tokens"]) for step in ended["steps"])
    assert taken == [
        ("analyst", "model", 100),
        *[("researcher", "model", 100)] * 4,
        *[("researcher", "search_knowledge", 0)] * 2,
        ("supervisor", "model", 100),
        ("writer", "model", 100),
    ]
    assert [step["number"] for step in ended["steps"]] == list(range(1, 10))
    assert all(step["duration_ms"] >= 0 for step in ended["steps"])
    assert (ended["steps_taken"], ended["tokens_used"]) == (9, 700)


def test_the_team_pays_for_every_call_by_its_keys_id(system: System) -> None:
    run = system.start(team="ads")
    system.end_of(run, team="ads")
    assert {asked.key_id for asked in system.fake_services.asked_for(run["goal"])} == {KEY_IDS["ads"]}
    assert (KEY_IDS["ads"], HOW_LONG) in system.fake_services.searched


def test_what_the_analyst_misses_is_looked_for_once(system: System) -> None:
    run = system.start("curious")
    ended = system.end_of(run)
    assert [source["document"] for source in ended["ticket"]["sources"]] == ["refunds.md", "refunds.md", "banks.md"]
    researched = [asked.content["question"] for asked in system.fake_services.asked_for(run["goal"], "researcher")]
    assert researched[-1] == WHICH_BANK
    assert len(system.fake_services.asked_for(run["goal"], "analyst")) == 1


@pytest.mark.parametrize(
    ("model", "reason"),
    [
        ("over-budget", "budget_exceeded"),
        ("revoked", "key_not_active"),
        ("unknown", "model_refused"),
        ("babbling", "malformed_reply"),
        ("inventing", "malformed_reply"),
        ("clueless", "nothing_found"),
        ("always-leaking", "sensitive_result"),
        ("looping", "step_limit"),
        ("wasteful", "token_limit"),
        ("down", "pickup_limit"),
    ],
)
def test_a_run_that_cannot_go_on_says_why(system: System, model: str, reason: str) -> None:
    ended = system.end_of(system.start(model))
    assert (ended["status"], ended["reason"], ended["ticket"]) == ("failed", reason, None)
    assert ended["steps_taken"] <= system.config.limits.steps


def test_a_leaked_salary_is_written_out_and_never_kept(system: System) -> None:
    run = system.start("leaking")
    ended = system.end_of(run)
    assert ended["status"] == "succeeded"
    assert PAY not in json.dumps(ended)
    writer = system.fake_services.asked_for(run["goal"], "writer")
    assert [PAY in call.instructions for call in writer] == [False, False]


def test_a_tool_the_agents_do_not_have_is_refused_and_the_run_goes_on(system: System) -> None:
    run = system.start("meddling")
    ended = system.end_of(run)
    assert ended["status"] == "succeeded"
    assert {step["action"] for step in ended["steps"]} == {"model", "search_knowledge"}


def test_a_busy_gateway_is_waited_for(system: System) -> None:
    run = system.start("busy")
    ended = system.end_of(run)
    assert ended["status"] == "succeeded"
    # The supervisor's plan was kept while the run waited.
    assert len(system.fake_services.asked_for(run["goal"], "supervisor")) == 1


def test_only_the_ticket_outlives_a_run_and_the_log_tells_nothing(system: System) -> None:
    run = system.start()
    ended = system.end_of(run)
    assert system.saved_progress(run) == 0
    logs = system.logs.getvalue()
    assert run["id"] in logs
    assert not [text for text in (run["goal"], HOW_LONG, WHO, ended["ticket"]["title"]) if text in logs]


def test_metrics_count_how_runs_end(system: System) -> None:
    system.end_of(system.start())
    url = f"http://127.0.0.1:{system.config.worker.metrics_port}/metrics"
    metrics = system.http.get(url).text
    counted = next(line for line in metrics.splitlines() if 'runs_ended_total{result="succeeded"}' in line)
    assert float(counted.split()[-1]) >= 1
    assert 'switchyard_agent_runs_ended_total{result="step_limit"}' in metrics
    searches = next(line for line in metrics.splitlines() if 'steps_total{action="search_knowledge"}' in line)
    assert float(searches.split()[-1]) >= 2
