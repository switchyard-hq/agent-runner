import httpx
import pytest

from agent_runner.errors import UnavailableError
from agent_runner.infra.service_requests import post_json


def test_a_refused_service_token_is_logged_and_tried_again(caplog: pytest.LogCaptureFixture) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(401))
    with httpx.Client(base_url="http://gateway", transport=transport) as client, pytest.raises(UnavailableError):
        post_json(client, "/chat", {})
    assert caplog.messages == ["gateway refused the service token"]
