"""A fake Amazon Bedrock on the loopback interface, for tests that start the real Claude
Code command line the Claude Agent SDK ships. Its model does what the user's message says:
each line ``TOOL:<name>:<json input>`` asks for that tool call, in order, and the last
tool's result comes back as the answer. No AWS, no network."""

import base64
import binascii
import json
import struct
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _frame(event: dict[str, Any]) -> bytes:
    """One chunk of the AWS event stream encoding."""
    payload = json.dumps(
        {"bytes": base64.b64encode(json.dumps(event).encode()).decode()}).encode()
    headers = b""
    for name, value in ((":event-type", "chunk"), (":content-type", "application/json"),
                        (":message-type", "event")):
        headers += bytes([len(name)]) + name.encode() + b"\x07"
        headers += struct.pack(">H", len(value)) + value.encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(payload), len(headers))
    prelude += struct.pack(">I", binascii.crc32(prelude))
    body = prelude + headers + payload
    return body + struct.pack(">I", binascii.crc32(body))


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(str(b.get("text", "")) for b in content or [] if isinstance(b, dict))


def _trailing_blocks(body: dict[str, Any]) -> list[dict[str, Any]]:
    """What came after the model's last turn: the command line may add messages of its own
    (the list of Skills, a Skill's text) behind the user's or the tool's."""
    blocks: list[dict[str, Any]] = []
    for message in reversed(body["messages"]):
        if message["role"] == "assistant":
            break
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        blocks = [*content, *blocks]
    return blocks


def _calls(text: str) -> list[tuple[str, str]]:
    """``(name, json input)`` of each line that asks for a tool call."""
    found = []
    for line in text.split("\n"):
        name, colon, arguments = line.partition("TOOL:")[2].partition(":")
        end = arguments.rfind("}") + 1
        if colon and name and arguments.startswith("{") and end:
            found.append((name, arguments[:end]))
    return found


def _decide(body: dict[str, Any]) -> dict[str, Any]:
    blocks = _trailing_blocks(body)
    asked = _calls("\n".join(
        _text_of(m["content"]) for m in body["messages"] if m["role"] == "user"))
    done = sum(m["role"] == "assistant" for m in body["messages"])
    if done < len(asked):  # the next of the calls the user listed, one per line
        name, arguments = asked[done]
        return {"type": "tool_use", "id": f"toolu_{done}", "name": name,
                "input": json.loads(arguments)}
    results = [_text_of(b.get("content")) for b in blocks if b.get("type") == "tool_result"]
    return {"type": "text", "text": "RESULT: " + "\n".join(results) if results else "ok"}


@contextmanager
def fake_bedrock():
    """Yields ``(base url, requests)``: every Messages body the command line sent."""
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, status: int, kind: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(404, "application/json", b"{}")

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            if "messages" not in body:
                self._send(404, "application/json", b"{}")
                return
            requests.append(body)
            block = _decide(body)
            stop = "tool_use" if block["type"] == "tool_use" else "end_turn"
            message = {
                "id": f"msg_{len(requests)}", "type": "message", "role": "assistant",
                "model": "fake",
                "content": [block], "stop_reason": stop, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
            if "stream" not in self.path:
                self._send(200, "application/json", json.dumps(message).encode())
                return
            if block["type"] == "tool_use":
                start = {**block, "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            else:
                start = {**block, "text": ""}
                delta = {"type": "text_delta", "text": block["text"]}
            events = [
                {"type": "message_start",
                 "message": {**message, "content": [], "stop_reason": None}},
                {"type": "content_block_start", "index": 0, "content_block": start},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                 "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            self._send(200, "application/vnd.amazon.eventstream", b"".join(map(_frame, events)))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
