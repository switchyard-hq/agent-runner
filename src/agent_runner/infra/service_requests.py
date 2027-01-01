"""Turns another service's refusal into what it means for a run."""

import logging
from collections.abc import Mapping

import httpx

from agent_runner.errors import UnavailableError
from agent_runner.runs.run import Reason, RunFailedError

_LOG = logging.getLogger(__name__)
# Refusals that waiting would not change, by their code.
_FINAL_REFUSALS = {"budget_exceeded": Reason.BUDGET_EXCEEDED, "key_not_active": Reason.KEY_NOT_ACTIVE}


def post_json(client: httpx.Client, path: str, body: Mapping[str, object]) -> httpx.Response:
    """Post body and return the answer, or raise what its refusal means."""
    try:
        response = client.post(path, json=body)
    except httpx.TransportError as err:
        raise UnavailableError from err
    if response.is_success:
        return response
    if reason := _FINAL_REFUSALS.get(_error_code(response)):
        raise RunFailedError(reason)
    # A 401 is about the service token: ours to fix, not the run's end.
    if response.status_code == httpx.codes.UNAUTHORIZED:
        _LOG.error("%s refused the service token", client.base_url.host)
    if response.is_server_error or response.status_code in {httpx.codes.TOO_MANY_REQUESTS, httpx.codes.UNAUTHORIZED}:
        raise UnavailableError(_retry_after(response))
    raise RunFailedError(Reason.MODEL_REFUSED)


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["code"])
    except (ValueError, KeyError, TypeError):
        return ""


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "")
    return float(value) if value.isdecimal() else 0
