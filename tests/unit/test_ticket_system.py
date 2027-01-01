"""What happens without a ticket system, and what is believed of one's answers."""

from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from agent_runner.infra.ticket_webhook import TicketWebhook
from agent_runner.runs.manage_runs import ManageRuns, NewRun, NoTicketSystemError
from agent_runner.runs.run import Requester, Ticket


def test_without_a_ticket_system_no_run_may_ask_for_a_ticket() -> None:
    runs = Mock()
    manager = ManageRuns(runs, Mock(kinds_in=lambda _: []), 10, creates_tickets=False)
    with pytest.raises(NoTicketSystemError):
        manager.start(NewRun(Requester(uuid4(), uuid4()), "Why?", "smart", None, create_ticket=True))
    runs.add.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "address"),
    [
        (httpx.Response(201, json={"url": "https://tickets.example/7"}), "https://tickets.example/7"),
        (httpx.Response(201, json={"url": "javascript:alert(1)"}), None),
        (httpx.Response(201, json={"url": "https://tickets.example/" + "7" * 2000}), None),
        (httpx.Response(200, json=["created"]), None),
        (httpx.Response(204), None),
    ],
)
def test_only_a_web_address_is_taken_from_the_answer(answer: httpx.Response, address: str | None) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: answer)) as client:
        created = TicketWebhook(client, "https://hooks.example").create(uuid4(), Ticket("Title", "Body [1]", ()))
    assert created == address
