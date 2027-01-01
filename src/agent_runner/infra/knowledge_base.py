"""Asks the knowledge base: what a team's files say, and whether a text is sensitive."""

from uuid import UUID

import httpx

from agent_runner.agents.agent_toolkit import Finding
from agent_runner.errors import UnavailableError
from agent_runner.infra.service_requests import post_json
from agent_runner.runs.run import RunFailedError


class KnowledgeBase:
    """Implements agent_toolkit.Knowledge, and TextCheck there and in manage_runs; client sends the service token."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def search(self, key_id: UUID, question: str) -> Finding | None:
        """Return a sourced answer, None if the files hold none."""
        answer = post_json(self._client, f"/internal/v1/keys/{key_id}/knowledge/query", {"question": question}).json()
        if not answer["found"]:
            return None
        return Finding(question=question, answer=answer["answer"], citations=answer["citations"])

    def kinds_in(self, text: str) -> list[str]:
        """Return the kinds of sensitive data text holds; without an answer nothing passes."""
        try:
            answer = post_json(self._client, "/internal/v1/text-check", {"text": text}).json()
        except RunFailedError as err:  # the knowledge base does not know this route: an older version
            raise UnavailableError from err
        return [str(kind) for kind in answer["sensitive"]]
