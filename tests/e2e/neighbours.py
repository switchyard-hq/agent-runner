"""team-manager, llm-gateway and knowledge-base as the agent runner meets them, over HTTP."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from typing import Any
from uuid import uuid4

SERVICE_TOKEN = "service-token-for-tests-" + "0" * 16
KEYS = {team: f"key-of-{team}" for team in ("search", "ads", "ops")}
KEY_IDS = {team: str(uuid4()) for team in KEYS}
_TEAM_IDS = {team: str(uuid4()) for team in KEYS}
EXPIRED_KEY = "key-that-expired"
# What the text check calls pay.
PAY = "$987,650"

HOW_LONG = "How long do refunds take?"
WHO = "Who approves refunds?"
WHICH_BANK = "Which bank delays refunds?"
_QUESTIONS = {
    "clueless": ["How fast does a swallow fly?"],
    "looping": [f"Refund question {number}?" for number in range(1, 5)],
}
_ANSWERS = {
    HOW_LONG: ("Refunds take ten days [2].", "refunds.md", "ten days, as the bank is asked by hand"),
    WHO: ("The finance lead approves refunds [2].", "refunds.md", "the finance lead approves each refund"),
    WHICH_BANK: ("Old Bank does [2].", "banks.md", "Old Bank answers by post"),
}
_KEY_PATH = re.compile("/internal/v1/keys/(?P<key_id>[^/]+)/(?P<route>chat/completions|knowledge/query)")


@dataclass(frozen=True)
class Asked:
    """A model call; agent is told by its instructions, content is what it was given."""

    key_id: str
    model: str
    agent: str
    instructions: str
    content: dict[str, Any]
    turn: int


class Neighbours(ThreadingHTTPServer):
    """All services on one port. The model's name picks how the model behaves."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.asked: list[Asked] = []
        self.searched: list[tuple[str, str]] = []
        self.checked: list[str] = []
        self.unexpected: list[str] = []
        # Set: the model named "hanging" answers.
        self.answering = Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def asked_for(self, goal: str, agent: str | None = None) -> list[Asked]:
        """Return the model calls made for a goal, so that tests need not clear what others caused."""
        return [a for a in list(self.asked) if a.content["goal"] == goal and agent in (None, a.agent)]


class _Handler(BaseHTTPRequestHandler):
    server: Neighbours

    def do_GET(self) -> None:
        if self.path != "/internal/v1/key-snapshot" or not self._from_a_service():
            return self._refuse(401, "invalid_service_token")
        credentials = [_credential(KEY_IDS[team], key, team, None) for team, key in KEYS.items()]
        credentials.append(_credential(str(uuid4()), EXPIRED_KEY, "search", "2020-01-01T00:00:00Z"))
        return self._answer(200, {"generated_at": "2026-12-30T00:00:00Z", "credentials": credentials})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"] or 0)).decode(errors="replace")
        target = _KEY_PATH.fullmatch(self.path)
        if not self._from_a_service() or not (target or self.path == "/internal/v1/text-check"):
            self.server.unexpected.append(self.path)
            return self._refuse(401, "invalid_service_token")
        request = json.loads(body)
        if not target:
            return self._check(request["text"])
        if target["route"] == "knowledge/query":
            return self._search(target["key_id"], request["question"])
        return self._chat(target["key_id"], request)

    def _check(self, text: str) -> None:
        self.server.checked.append(text)
        if "outage" in text:
            return self._refuse(503, "not_ready")
        return self._answer(200, {"sensitive": ["pay"] if PAY in text else []})

    def _search(self, key_id: str, question: str) -> None:
        self.server.searched.append((key_id, question))
        if question not in _ANSWERS:
            return self._answer(200, {"answer": "I can't find this in the documents.", "found": False, "citations": []})
        answer, document, quote = _ANSWERS[question]
        citation = {"id": 2, "document": document, "section": "Refunds", "quote": quote}
        return self._answer(200, {"answer": answer, "found": True, "citations": [citation]})

    def _chat(self, key_id: str, request: dict[str, Any]) -> None:
        instructions, content = (m["content"] for m in request["messages"][:2])
        agent = re.findall(r"You are (?:the|an?) (\w+)", instructions)[0]
        turn = sum(m["role"] == "assistant" for m in request["messages"]) + 1
        asked = Asked(key_id, request["model"], agent, instructions, json.loads(content), turn)
        calls_before = len(self.server.asked_for(asked.content["goal"]))
        self.server.asked.append(asked)
        match asked.model:
            case "over-budget":
                return self._refuse(429, "budget_exceeded")
            case "revoked":
                return self._refuse(403, "key_not_active")
            case "unknown":
                return self._refuse(404, "model_not_found")
            case "down":
                return self._refuse(503, "upstream_unavailable")
            case "busy" if calls_before == 1:
                return self._refuse(429, "rate_limit_exceeded", {"Retry-After": "1"})
            case "hanging" if asked.content.get("question") == WHO:
                self.server.answering.wait(30)
        message = _message(asked)
        reason = "tool_calls" if "tool_calls" in message else "stop"
        usage = {"total_tokens": 6000 if asked.model == "wasteful" else 100}
        return self._answer(200, {"choices": [{"message": message, "finish_reason": reason}], "usage": usage})

    def _from_a_service(self) -> bool:
        return self.headers["Authorization"] == f"Bearer {SERVICE_TOKEN}"

    def _refuse(self, status: int, code: str, headers: dict[str, str] | None = None) -> None:
        self._answer(status, {"error": {"message": "refused", "type": "invalid_request_error", "code": code}}, headers)

    def _answer(self, status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        content = json.dumps(body).encode()
        try:
            self.send_response(status)
            for name, value in ({"Content-Length": str(len(content))} | (headers or {})).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(content)
        except ConnectionError:
            """The caller was killed."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base class's name
        """Stay quiet."""


def _credential(key_id: str, key: str, team: str, expires_at: str | None) -> dict[str, Any]:
    limits = {"rate_limit_rps": 0, "rate_limit_burst": 0, "budget_micros": 0}
    return {
        "key_id": key_id,
        "key_hash": sha256(key.encode()).hexdigest(),
        "expires_at": expires_at,
        "team": {"id": _TEAM_IDS[team], "slug": team, **limits},
    }


def _message(asked: Asked) -> dict[str, Any]:
    if asked.agent == "researcher":
        return _researcher(asked)
    if asked.model == "babbling":
        return {"role": "assistant", "content": "Sure! Here you go."}
    reply: dict[str, Any]
    match asked.agent:
        case "supervisor":
            reply = {"questions": _QUESTIONS.get(asked.model, [HOW_LONG, WHO])}
        case "analyst":
            reply = {"questions": [WHICH_BANK] if asked.model == "curious" else []}
        case _:
            corrected = asked.instructions.endswith("without any pay.")
            reply = {"title": "Speed up refunds", "body": _body(asked, corrected=corrected)}
    return {"role": "assistant", "content": f"```json\n{json.dumps(reply)}\n```"}


def _researcher(asked: Asked) -> dict[str, Any]:
    if asked.turn > 1 and asked.model != "looping":
        return {"role": "assistant", "content": "done"}
    names = ["delete_every_file", "search_knowledge"] if asked.model == "meddling" else ["search_knowledge"]
    arguments = json.dumps({"question": asked.content["question"]})
    calls = [
        {"id": f"call_{number}", "type": "function", "function": {"name": name, "arguments": arguments}}
        for number, name in enumerate(names)
    ]
    return {"role": "assistant", "content": None, "tool_calls": calls}


def _body(asked: Asked, *, corrected: bool) -> str:
    match asked.model:
        case "leaking" if not corrected:
            return f"Omar gets {PAY} [1]."
        case "always-leaking":
            return f"Omar gets {PAY} [1]."
        case "inventing":
            return "Refunds are instant [9]."
    return " ".join(fact["answer"] for fact in asked.content["findings"]) + " See also [9]."


@contextmanager
def run_neighbours() -> Iterator[Neighbours]:
    """Serve until the block ends."""
    server = Neighbours()
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server
    finally:
        server.answering.set()
        server.shutdown()
        thread.join()
        server.server_close()
