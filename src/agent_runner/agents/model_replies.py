"""Reads what models reply, and believes only what can be checked."""

import re

from pydantic import BaseModel, ValidationError

from agent_runner.runs.run import Reason, Source, Ticket

_SOURCE_MARKER = re.compile(r"\s?\[(\d+)\]")
_LONGEST_TITLE = 200
# The knowledge base checks texts up to 20,000 characters, title included.
_LONGEST_BODY = 15_000
_LONGEST_QUESTION = 2000

# What a model is told about a reply that cannot be used.
_ASK_FOR_JSON = "Reply with the one JSON object asked for and nothing else."
_ASK_FOR_QUESTION = "Give at least one question."
_ASK_FOR_TICKET = "Give a short title and a body."
_ASK_FOR_SOURCES = "Put the number of its source after each statement, like [1]."


class RejectedReplyError(Exception):
    """The reply cannot be used; correction tells the model why, without repeating it."""

    def __init__(self, correction: str, reason: Reason = Reason.MALFORMED_REPLY) -> None:
        self.correction = correction
        self.reason = reason
        super().__init__(reason)


class _Questions(BaseModel):
    questions: list[str]


class _Draft(BaseModel):
    title: str
    body: str


class _SearchArguments(BaseModel):
    text: str


def read_questions(raw: str, most: int) -> list[str]:
    """Return the questions handed out, the first ones if there are too many, without repeats."""
    questions = _parse(_Questions, raw).questions
    return list(dict.fromkeys(_cut(question) for question in questions if question.strip()))[:most]


def read_plan(raw: str, most: int) -> list[str]:
    """Return a plan's questions, of which there must be one."""
    if questions := read_questions(raw, most):
        return questions
    raise RejectedReplyError(_ASK_FOR_QUESTION)


def read_search(arguments: str) -> str | None:
    """Return the question a tool call asks, None if it asks none."""
    try:
        return _cut(_SearchArguments.model_validate_json(arguments).text) or None
    except ValidationError:
        return None


def read_ticket(raw: str, sources: tuple[Source, ...]) -> Ticket:
    """Return the ticket with only the sources it refers to; one is required."""
    draft = _parse(_Draft, raw)
    title, body = " ".join(draft.title.split()), draft.body.strip()
    if not title or not body or len(title) > _LONGEST_TITLE or len(body) > _LONGEST_BODY:
        raise RejectedReplyError(_ASK_FOR_TICKET)
    known = {source.id: source for source in sources}
    # A marker for a source that does not exist would point at nothing.
    body = _SOURCE_MARKER.sub(lambda marker: marker[0] if int(marker[1]) in known else "", body)
    used = {int(number) for number in _SOURCE_MARKER.findall(body)}
    if not used:
        raise RejectedReplyError(_ASK_FOR_SOURCES)
    return Ticket(title, body, tuple(source for source in sources if source.id in used))


def renumber(answer: str, numbers: dict[int, int]) -> str:
    """Return answer with its source markers replaced; those without a new number are dropped."""
    return _SOURCE_MARKER.sub(
        lambda marker: f" [{numbers[int(marker[1])]}]" if int(marker[1]) in numbers else "", answer
    )


def _cut(question: str) -> str:
    return question.strip()[:_LONGEST_QUESTION]


def _parse[T: BaseModel](form: type[T], raw: str) -> T:
    try:
        return form.model_validate_json(_unfenced(raw))
    except ValidationError as err:
        raise RejectedReplyError(_ASK_FOR_JSON) from err


def _unfenced(raw: str) -> str:
    """Return the reply without the Markdown fence some models put around JSON."""
    text = raw.strip()
    if text.startswith("```") and text.endswith("```"):
        return text.strip("`").removeprefix("json")
    return text
