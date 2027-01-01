"""Creates tickets by calling the address the operator set, behind which any ticket system can be."""

import logging
from dataclasses import asdict
from uuid import UUID

import httpx

from agent_runner.errors import UnavailableError
from agent_runner.runs.run import Reason, RunFailedError, Ticket

_LOG = logging.getLogger(__name__)
_LONGEST_URL = 2000
# Answers after which trying again can help. 401 and 403: the token is the operator's to fix.
_TEMPORARY_REFUSALS = {
    httpx.codes.UNAUTHORIZED,
    httpx.codes.FORBIDDEN,
    httpx.codes.REQUEST_TIMEOUT,
    httpx.codes.TOO_MANY_REQUESTS,
}


class TicketWebhook:
    """Implements runs.work_on_runs.TicketSystem; client sends the token."""

    def __init__(self, client: httpx.Client, url: str) -> None:
        self._client = client
        self._url = url

    def create(self, run_id: UUID, ticket: Ticket) -> str | None:
        """Create the ticket and return its address, if the answer names one.

        The run's ID goes along as the idempotency key: after a lost answer the
        same ticket is sent again, and the receiver must not create a second one.
        """
        body = {"id": str(run_id)} | asdict(ticket)
        try:
            response = self._client.post(self._url, json=body, headers={"Idempotency-Key": str(run_id)})
        except httpx.TransportError as err:
            raise UnavailableError from err
        if response.is_server_error or response.status_code in _TEMPORARY_REFUSALS:
            _LOG.warning("the ticket system answered %d", response.status_code)
            raise UnavailableError
        if not response.is_success:
            raise RunFailedError(Reason.TICKET_REFUSED)
        return _address_in(response)


def _address_in(response: httpx.Response) -> str | None:
    """Return the "url" of a JSON answer; the console shows it as a link, so nothing but a web address passes."""
    try:
        address = response.json()["url"]
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(address, str) and address.startswith(("https://", "http://")) and len(address) <= _LONGEST_URL:
        return address
    return None
