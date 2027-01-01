"""What every agent of a run works with: a model and a search, both counted against the run's limits."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from threading import Event
from typing import Any, Protocol, TypedDict
from uuid import UUID

from agent_runner.agents.model_replies import RejectedReplyError
from agent_runner.runs.run import EarlierRun, Reason, RunFailedError
from agent_runner.runs.work_on_runs import HeldRun, StoppingError

type Message = dict[str, Any]

SEARCH_ACTION = "search_knowledge"
MODEL_ACTION = "model"
_MODEL_ATTEMPTS = 2


class Citation(TypedDict):
    """A checked quote from one of the team's files."""

    id: int
    document: str
    section: str
    quote: str


class Finding(TypedDict):
    """What the knowledge base answered; its own words, never an agent's."""

    question: str
    answer: str
    citations: list[Citation]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A tool a model asks for; arguments is JSON as the model wrote it."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class Reply:
    """What a model answered; message is to be sent back as it came."""

    text: str
    tool_calls: tuple[ToolCall, ...]
    tokens: int
    message: Message


class Model(Protocol):
    """A language model, paid for by the team whose key has the ID."""

    def reply(self, key_id: UUID, model: str, messages: Sequence[Message], tools: Sequence[Message]) -> Reply:
        """Return the model's reply."""
        ...


class Knowledge(Protocol):
    """The files the key's team may read."""

    def search(self, key_id: UUID, question: str) -> Finding | None:
        """Return a sourced answer, None if the files hold none."""
        ...


class TextCheck(Protocol):
    """Knows what is sensitive."""

    def kinds_in(self, text: str) -> list[str]:
        """Return the kinds of sensitive data text holds."""
        ...


class Memory(Protocol):
    """The finished runs of the run's own team."""

    def recall(self, run: HeldRun, most: int) -> Sequence[EarlierRun]:
        """Return those with a goal like the run's, the likest first."""
        ...


class StepLog(Protocol):
    """Counts and records steps."""

    def begin_step(self, run: HeldRun, agent: str, action: str) -> int:
        """Record a step before it is taken, unless the run may take no more; return its number."""
        ...

    def end_step(self, run: HeldRun, number: int, tokens: int) -> None:
        """Record that a step is done, and what it used."""
        ...


@dataclass(frozen=True, slots=True)
class AgentServices:
    """What the agents of every run share; stop is set when the process is to end."""

    model: Model
    knowledge: Knowledge
    text_check: TextCheck
    memory: Memory
    steps: StepLog
    stop: Event


class AgentToolkit:
    """One run's access to the services. Every step goes through here, so none escapes the limits."""

    def __init__(self, services: AgentServices, run: HeldRun) -> None:
        self._services = services
        self._run = run

    def ask_model(self, agent: str, messages: Sequence[Message], tools: Sequence[Message] = ()) -> Reply:
        """Return the model's reply to the agent."""
        number = self._begin_step(agent, MODEL_ACTION)
        reply = self._services.model.reply(self._run.key_id, self._run.model, messages, tools)
        self._services.steps.end_step(self._run, number, reply.tokens)
        return reply

    def ask_model_until_valid[T](
        self, agent: str, messages: Callable[[str], Sequence[Message]], read: Callable[[str], T]
    ) -> T:
        """Return what read makes of the reply; a rejected one is asked for once more, saying what was wrong."""
        correction = ""
        reason = Reason.MALFORMED_REPLY
        for _ in range(_MODEL_ATTEMPTS):
            try:
                return read(self.ask_model(agent, messages(correction)).text)
            except RejectedReplyError as error:
                correction, reason = error.correction, error.reason
        raise RunFailedError(reason)

    def search_knowledge(self, agent: str, question: str) -> Finding | None:
        """Return what the team's files say, None if nothing."""
        number = self._begin_step(agent, SEARCH_ACTION)
        finding = self._services.knowledge.search(self._run.key_id, question)
        self._services.steps.end_step(self._run, number, 0)
        return finding

    def recall(self, most: int) -> list[EarlierRun]:
        """Return the team's similar runs, but none the check for sensitive data would refuse today."""
        earlier = self._services.memory.recall(self._run, most) if most else ()
        return [run for run in earlier if not self.kinds_in(f"{run.goal}\n\n{run.ticket_title}")]

    def kinds_in(self, text: str) -> list[str]:
        """Return the kinds of sensitive data text holds."""
        return self._services.text_check.kinds_in(text)

    def _begin_step(self, agent: str, action: str) -> int:
        if self._services.stop.is_set():
            raise StoppingError
        return self._services.steps.begin_step(self._run, agent, action)
