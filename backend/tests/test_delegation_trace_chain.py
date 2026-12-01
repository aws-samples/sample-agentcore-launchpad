"""Delegation (Task 8): a delegating turn's ``delegation_trace`` reaches the
synchronous invoke result (``result["delegation_trace"]``), never the chat stream
that the console and the public ``/v1`` stream share, and never past an output
guardrail (the trace quotes Specialist replies, which are not screened)."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import app.services.chat as chat_service
from app.core.db import SessionLocal
from app.models.ledger import Agent
from app.services import invoke
from app.services.agentcore import runtime
from tests.conftest import ws_ctx
from tests.test_chat_api import make_active_agent

TRACE = [
    {"stage": "discover", "query": "q", "hits": []},
    {"stage": "invoke", "agent": "billing", "reply": "an excerpt"},
]


def _body(trace=TRACE) -> bytes:
    complete = {"event": "complete", "result": "hi"}
    if trace is not None:
        complete["delegation_trace"] = trace
    return (b'data: {"event": "delta", "text": "hi"}\n\n'
            b"data: " + json.dumps(complete).encode() + b"\n\n")


class _Stream:
    def __init__(self, body: bytes):
        self.body = body

    def iter_lines(self, chunk_size=None):
        return iter(self.body.splitlines())

    def read(self):
        return self.body


class _Client:
    def __init__(self, body: bytes):
        self.body = body

    def invoke_agent_runtime(self, **_):
        return {"contentType": "text/event-stream", "response": _Stream(self.body)}


# ── runtime normalizer → synchronous result ─────────────────────────────────────


def test_invoke_runtime_text_returns_the_trace():
    out = runtime.invoke_runtime_text(_Client(_body()), "arn:x", "q", session_id="s" * 40)
    assert out["text"] == "hi" and out["delegation_trace"] == TRACE


def test_the_bearer_twin_returns_the_trace_too():
    @contextmanager
    def http(url, headers, body):
        yield SimpleNamespace(status_code=200, headers={"content-type": "text/event-stream"},
                              iter_lines=lambda: iter(_body().splitlines()),
                              read=lambda: _body())

    out = runtime.invoke_runtime_text_bearer("us-east-1", "arn:x", "tok", "q",
                                             http_response=http)
    assert out["text"] == "hi" and out["delegation_trace"] == TRACE


@pytest.mark.parametrize("trace", [None, [], "not-a-list", {"stage": "discover"}])
def test_no_usable_trace_means_no_key(trace):
    out = runtime.invoke_runtime_text(_Client(_body(trace)), "arn:x", "q")
    assert out["text"] == "hi" and "delegation_trace" not in out


def test_the_stream_carries_it_as_one_event_after_the_text():
    events = list(runtime.stream_runtime_events(_Client(_body()), "arn:x", "q"))
    assert [e["event"] for e in events] == ["delta", "delegation_trace"]
    assert events[1]["data"] == {"trace": TRACE}


def test_a_trace_alone_is_not_a_readable_reply():
    # a stream whose only content is a trace is still an empty turn
    body = b"data: " + json.dumps(
        {"event": "complete", "result": "", "delegation_trace": TRACE}).encode() + b"\n\n"
    with pytest.raises(Exception, match="format the console cannot read"):
        list(runtime.stream_runtime_events(_Client(body), "arn:x", "q"))


# ── the chat stream (console SSE and /v1 invoke-stream) never forwards it ───────


@pytest.mark.parametrize("status_events", [False, True])
def test_chat_stream_never_forwards_it(monkeypatch, status_events):
    db = SessionLocal()
    agent = db.get(Agent, make_active_agent(method="zip_runtime", name="router-agent"))
    db.close()
    native = [
        {"event": "delta", "data": {"text": "hi"}},
        {"event": "delegation_trace", "data": {"trace": TRACE}},
    ]
    monkeypatch.setattr(chat_service, "invoke_agent_events", lambda *a, **k: iter(native))
    events = list(chat_service.chat_stream(agent, "q", workspace=ws_ctx(),
                                           status_events=status_events))
    kinds = [e["event"] for e in events]
    assert "delegation_trace" not in kinds
    assert kinds[0] == "meta" and kinds[-1] == "done" and "delta" in kinds


# ── the invoke entry point: dropped under an output guardrail ───────────────────


def _agent(spec: dict):
    return SimpleNamespace(id="a1", name="a", method="zip_runtime", arn="arn:rt",
                           spec=spec, workspace_id="default", endpoint_mode=None,
                           inbound_auth_config=None)


@pytest.mark.parametrize("guarded", [True, False])
def test_a_guardrail_turn_drops_the_trace(monkeypatch, guarded):
    spec = {"guardrail": {"enabled": True, "mode": "anonymize"}} if guarded else {}
    monkeypatch.setattr(invoke, "_agent_workspace", lambda agent, ws: SimpleNamespace())
    monkeypatch.setattr(invoke.guardrail, "screen",
                        lambda text, **_k: SimpleNamespace(text=text))
    monkeypatch.setattr(invoke.answer_rules, "match_for_agent", lambda agent, prompt: None)
    monkeypatch.setattr(invoke, "_dispatch_invoke", lambda *a, **k: {
        "text": "hi", "session_id": "s", "delegation_trace": TRACE})
    result = invoke.invoke_agent_text(_agent(spec), "q")
    assert result["text"] == "hi"
    assert ("delegation_trace" in result) is not guarded
