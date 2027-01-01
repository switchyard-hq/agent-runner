"""How findings are put together for the agents that read them."""

from agent_runner.agents.agent_toolkit import Citation, Finding
from agent_runner.agents.roles import number_sources


def finding(answer: str, *quotes: str) -> Finding:
    citations = [
        Citation(id=number, document="a.md", section="A", quote=quote) for number, quote in enumerate(quotes, start=1)
    ]
    return Finding(question="Why?", answer=answer, citations=citations)


def test_sources_are_numbered_across_findings_and_the_same_one_only_once() -> None:
    facts, sources = number_sources([finding("Slow [1], old [2].", "x", "y"), finding("New [1], old [2].", "z", "y")])
    assert [fact["answer"] for fact in facts] == ["Slow [1], old [2].", "New [3], old [2]."]
    assert [(source.id, source.quote) for source in sources] == [(1, "x"), (2, "y"), (3, "z")]
