"""Asks language models through llm-gateway, for the team whose key has the ID given."""

from collections.abc import Sequence
from uuid import UUID

import httpx

from agent_runner.agents.agent_toolkit import Message, Reply, ToolCall
from agent_runner.infra.service_requests import post_json


class GatewayModel:
    """Implements agents.agent_toolkit.Model; client sends the service token."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def reply(self, key_id: UUID, model: str, messages: Sequence[Message], tools: Sequence[Message]) -> Reply:
        """Return the model's reply."""
        body = {"model": model, "messages": list(messages)} | ({"tools": list(tools)} if tools else {})
        answer = post_json(self._client, f"/internal/v1/keys/{key_id}/chat/completions", body).json()
        choice = answer["choices"][0]
        message = choice["message"]
        # Calls that were cut short carry another finish_reason and must not be run.
        asked = message.get("tool_calls") or [] if choice.get("finish_reason") == "tool_calls" else []
        calls = tuple(ToolCall(call["id"], call["function"]["name"], call["function"]["arguments"]) for call in asked)
        tokens = (answer.get("usage") or {}).get("total_tokens", 0)
        return Reply(message.get("content") or "", calls, tokens, message)
