import httpx
import pytest

from agent_runner.infra.refusals import send
from agent_runner.unavailable import UnavailableError


def test_a_refused_service_token_is_logged_and_tried_again(caplog: pytest.LogCaptureFixture) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(401))
    with httpx.Client(base_url="http://gateway", transport=transport) as client, pytest.raises(UnavailableError):
        send(client, "/chat", {})
    assert caplog.messages == ["gateway refused the service token"]
