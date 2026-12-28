"""A local AgentCore Memory data plane for tests that run generated agent code.

The generated runtimes write through the real ``bedrock-agentcore`` SDK and boto3, so what
they send is only visible on the wire. This serves the four operations they use on
127.0.0.1, keeps the events, and records every request body.
"""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote


class FakeMemoryService:
    def __init__(self) -> None:
        self.events: list[dict] = []  # CreateEvent bodies, plus memoryId and eventId
        self.retrievals: list[dict] = []
        self.url = ""

    def create_event(self, memory_id: str, body: dict) -> dict:
        event = {**body, "memoryId": memory_id, "eventId": f"{len(self.events)}#event"}
        self.events.append(event)
        return {"event": {k: v for k, v in event.items() if k != "extractionMode"}}

    def list_events(self, memory_id: str, actor: str, session: str, body: dict) -> dict:
        found = [
            {k: v for k, v in e.items() if k != "extractionMode"} for e in self.events
            if (e["memoryId"], e["actorId"], e.get("sessionId")) == (memory_id, actor, session)
            and all(_matches(e, f) for f in (body.get("filter") or {}).get("eventMetadata", []))
        ]
        return {"events": found[::-1]}  # newest first, as the service answers

    def retrieve(self, memory_id: str, body: dict) -> dict:
        self.retrievals.append({**body, "memoryId": memory_id})
        return {"memoryRecordSummaries": [{
            "memoryRecordId": "mem-" + "0" * 36, "content": {"text": "prefers tables"},
            "memoryStrategyId": "s", "namespaces": [], "createdAt": 1.0,
        }]}


def _matches(event: dict, condition: dict) -> bool:
    value = (event.get("metadata") or {}).get(condition["left"]["metadataKey"])
    if condition["operator"] == "EXISTS":
        return value is not None
    if condition["operator"] == "NOT_EXISTS":
        return value is None
    return value == condition["right"]["metadataValue"]


@contextmanager
def serve(monkeypatch):
    """The service on a free loopback port, with boto3 pointed at it."""
    service = FakeMemoryService()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — http.server's name
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size) or b"{}")
            # split before unquoting: an id may carry an encoded "/"
            match [unquote(part) for part in self.path.split("/")]:
                case ["", "memories", memory_id, "events"]:
                    answer = service.create_event(memory_id, body)
                case ["", "memories", memory_id, "actor", actor, "sessions", session]:
                    answer = service.list_events(memory_id, actor, session, body)
                case ["", "memories", memory_id, "retrieve"]:
                    answer = service.retrieve(memory_id, body)
                case _:
                    self.send_error(404, self.path)
                    return
            data = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    service.url = f"http://127.0.0.1:{server.server_port}"
    for key, value in {
        "AWS_ENDPOINT_URL": service.url, "AWS_REGION": "us-west-2",
        "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
        "NO_PROXY": "127.0.0.1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    try:
        yield service
    finally:
        server.shutdown()
        server.server_close()
