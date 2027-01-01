"""What a log line may hold."""

import json
import logging

import pytest

from agent_runner.json_logs import set_up_logs


def test_an_error_is_logged_without_its_message(capsys: pytest.CaptureFixture[str]) -> None:
    set_up_logs("info")
    try:
        raise ValueError("the goal itself")  # noqa: EM101, TRY003, TRY301 - the message is the point
    except ValueError:
        logging.getLogger("agent_runner.test").exception("run broke", extra={"run_id": "r1", "goal": "secret"})
    logging.getLogger("some.library").warning("could not send %s", "the prompt")
    own, library = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert (own["error"], own["run_id"], own["message"]) == ("ValueError", "r1", "run broke")
    assert not [word for word in ("goal itself", "secret") if word in json.dumps(own)]
    assert library["message"] == "could not send %s"
