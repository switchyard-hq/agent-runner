"""Writes the HTTP API's description, which the admin console generates its types from."""

import json
from pathlib import Path
from unittest.mock import Mock

from agent_runner.infra.rest_api import create_app
from agent_runner.infra.rest_console_api import add_console_routes

app = create_app(Mock(), Mock(), Mock(), "", [])
add_console_routes(app, Mock(), Mock(), Mock())
description = json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"
Path("api/openapi/agent-runner.json").write_text(description, encoding="utf-8", newline="\n")
