"""What is believed of a model's reply."""

import json

import pytest

from agent_runner.agents.replies import (
    RejectedReplyError,
    read_plan,
    read_questions,
    read_search,
    read_ticket,
    renumber,
)
from agent_runner.runs.run import Source

SOURCES = (Source(1, "refunds.md", "Refunds", "ten days"), Source(2, "banks.md", "Banks", "by post"))


def ticket(title: str = "Refunds", body: str = "Slow [2].") -> str:
    return json.dumps({"title": title, "body": body})


def test_a_ticket_keeps_only_the_sources_it_refers_to() -> None:
    read = read_ticket(ticket(body="They take long [2] and longer [7]."), SOURCES)
    assert (read.body, read.sources) == ("They take long [2] and longer.", (SOURCES[1],))


def test_a_title_is_one_line() -> None:
    assert read_ticket(ticket(title=" Slow\n refunds "), SOURCES).title == "Slow refunds"


@pytest.mark.parametrize(
    "raw",
    [
        "Here you go!",
        "[]",
        '{"title": "Refunds"}',
        ticket(title=" "),
        ticket(title="x" * 201),
        ticket(body=""),
        ticket(body="x" * 15_000 + " [1]"),
        ticket(body="No source."),
        ticket(body="No such source [3]."),
    ],
)
def test_a_ticket_that_cannot_be_used_is_rejected(raw: str) -> None:
    with pytest.raises(RejectedReplyError):
        read_ticket(raw, SOURCES)


def test_questions_are_trimmed_told_apart_and_limited() -> None:
    raw = '```json\n{"questions": [" Who? ", "Who?", "", "When?", "Why?"]}\n```'
    assert read_questions(raw, 2) == ["Who?", "When?"]


def test_a_plan_needs_a_question_but_a_review_does_not() -> None:
    assert read_questions('{"questions": []}', 4) == []
    with pytest.raises(RejectedReplyError):
        read_plan('{"questions": [" "]}', 4)


@pytest.mark.parametrize(
    ("arguments", "question"),
    [('{"question": " Who? "}', "Who?"), ('{"question": ""}', None), ('{"q": "Who?"}', None), ("not JSON", None)],
)
def test_a_search_needs_a_question(arguments: str, question: str | None) -> None:
    assert read_search(arguments) == question


def test_markers_are_renumbered_and_those_of_unknown_sources_dropped() -> None:
    assert renumber("Ten days [1], by post [2] [3].", {1: 4, 2: 1}) == "Ten days [4], by post [1]."
