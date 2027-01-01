"""The job "research a question, then draft a ticket", as a LangGraph graph.

    supervisor --> researchers, side by side --> analyst --> writer
                        ^                          |
                        +------ what is missing ---+

LangGraph saves what each of them returned as soon as it did, so a run that
is picked up again repeats only what was not finished.
"""

import operator
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from langsmith import tracing_context

from agent_runner.agents.agent_toolkit import AgentServices, AgentToolkit, Finding
from agent_runner.agents.roles import plan, research, review, write
from agent_runner.runs.run import Source, Ticket
from agent_runner.runs.work_on_runs import HeldRun

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig


class _State(TypedDict):
    """What is saved between steps: plain values only, as the saver refuses to load anything else."""

    goal: str
    asked: Annotated[list[str], operator.add]
    open_questions: list[str]
    findings: Annotated[list[Finding], operator.add]
    rounds: int
    ticket: dict[str, Any]


class _Question(TypedDict):
    goal: str
    question: str


@dataclass(frozen=True, slots=True)
class DelegationLimits:
    """How far work may be handed out: questions at a time, rounds of them, and earlier runs to plan with."""

    questions: int
    rounds: int
    earlier_runs: int


class DraftTicket:
    """Implements runs.work_on_runs.Job."""

    def __init__(
        self, services: AgentServices, saver: BaseCheckpointSaver[Any], delegation_limits: DelegationLimits
    ) -> None:
        self._services = services
        self._saver = saver
        self._delegation_limits = delegation_limits

    def work(self, run: HeldRun) -> Ticket:
        """Start the run, or go on where it was left, and return its ticket."""
        graph = self._graph(AgentToolkit(self._services, run))
        config: RunnableConfig = {
            "configurable": {"thread_id": str(run.id)},
            "max_concurrency": self._delegation_limits.questions,
        }
        begun = self._saver.get_tuple(config) is not None
        # LangChain would send every prompt to LangSmith if the environment said so.
        with tracing_context(enabled=False):
            state = graph.invoke(None if begun else {"goal": run.goal}, config, durability="sync")
        stored = state["ticket"]
        return Ticket(stored["title"], stored["body"], tuple(Source(**source) for source in stored["sources"]))

    def _graph(self, toolkit: AgentToolkit) -> Any:  # noqa: ANN401 - LangGraph's type has four parameters of its own
        limits = self._delegation_limits

        def supervisor(state: _State) -> dict[str, Any]:
            questions = plan(toolkit, state["goal"], toolkit.recall(limits.earlier_runs), limits.questions)
            return {"open_questions": questions, "asked": questions, "rounds": 1}

        def researcher(state: _Question) -> dict[str, Any]:
            return {"findings": research(toolkit, state["goal"], state["question"])}

        def analyst(state: _State) -> dict[str, Any]:
            if state["rounds"] >= limits.rounds:
                return {"open_questions": []}  # nobody could look for what is missing
            questions = review(toolkit, state["goal"], state["asked"], state["findings"], limits.questions)
            return {"open_questions": questions, "asked": questions, "rounds": state["rounds"] + 1}

        def writer(state: _State) -> dict[str, Any]:
            return {"ticket": asdict(write(toolkit, state["goal"], state["findings"]))}

        def delegate(state: _State) -> list[Send] | str:
            tasks = [
                Send("researcher", _Question(goal=state["goal"], question=question))
                for question in state["open_questions"]
            ]
            return tasks or "writer"

        graph = StateGraph(_State)
        graph.add_node("supervisor", supervisor)
        graph.add_node("researcher", researcher, input_schema=_Question)
        graph.add_node("analyst", analyst)
        graph.add_node("writer", writer)
        graph.add_edge(START, "supervisor")
        graph.add_conditional_edges("supervisor", delegate, ["researcher", "writer"])
        graph.add_edge("researcher", "analyst")
        graph.add_conditional_edges("analyst", delegate, ["researcher", "writer"])
        graph.add_edge("writer", END)
        return graph.compile(checkpointer=self._saver)
