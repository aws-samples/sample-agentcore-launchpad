"""A2A demo route: a delegating agent through the shared invoke chain, answered as
an SSE stream (``heartbeat`` frames while the turn runs, then one ``result`` or
``error``) because a delegating turn outlasts the sync deadline."""

import json
import threading
import time

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent
from tests.conftest import TEST_PROJECT


def sse_events(res) -> list[tuple[str, dict]]:
    """The ``(event, data)`` frames of an SSE body; comments are skipped."""
    out: list[tuple[str, dict]] = []
    for frame in res.text.split("\n\n"):
        event, data = "message", ""
        for line in frame.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if data:
            out.append((event, json.loads(data)))
    return out


def final_event(res) -> tuple[str, dict]:
    """The one non-heartbeat frame of a demo stream (asserted to be the last)."""
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/event-stream")
    events = sse_events(res)
    finals = [e for e in events if e[0] != "heartbeat"]
    assert len(finals) == 1 and events[-1] == finals[0], events
    return finals[0]


def _mk_agent(**kw) -> str:
    """A delegating (Routing) agent unless ``spec`` says otherwise."""
    db = SessionLocal()
    agent = Agent(**{
        "workspace_id": DEFAULT_WORKSPACE_ID, "project_id": TEST_PROJECT,
        "name": "front-desk", "method": "zip_runtime", "status": "active",
        "arn": "arn:aws:bedrock-agentcore:us-west-2:1:runtime/fd-1",
        "spec": {"system_prompt": "s", "protocol": "http", "delegation": {"allow": []}},
        **kw,
    })
    db.add(agent)
    db.commit()
    agent_id = agent.id
    db.close()
    return agent_id


def test_demo_returns_answer_and_trace_through_the_invoke_chain(client, monkeypatch):
    from app.routers import registry as registry_router

    seen = {}

    def fake_invoke(agent, prompt, **kw):
        seen.update(kw, prompt=prompt, agent=agent.id)
        return {"text": "[via faq] 30 days.", "session_id": "s" * 40,
                "delegation_trace": [{"stage": "discover", "query": "refunds", "hits": []}]}

    monkeypatch.setattr(registry_router, "invoke_agent_text", fake_invoke)
    agent_id = _mk_agent()
    res = client.post("/api/registry/a2a-demo", json={"agent_id": agent_id, "question": "refund?"})
    event, body = final_event(res)
    assert event == "result"
    assert body["answer"].startswith("[via faq]") and body["trace"][0]["stage"] == "discover"
    assert body["session_id"] == "s" * 40 and isinstance(body["latency_ms"], int)
    assert seen["prompt"] == "refund?" and seen["actor_id"] == f"{agent_id}__a2a-demo"
    assert seen["agent"] == agent_id and seen["workspace"].id == DEFAULT_WORKSPACE_ID


def test_demo_answers_an_empty_trace_when_the_turn_carries_none(client, monkeypatch):
    """A canary-routed or guardrail-screened turn returns text only: the demo answers
    with an empty trace instead of failing."""
    from app.routers import registry as registry_router

    monkeypatch.setattr(registry_router, "invoke_agent_text",
                        lambda agent, prompt, **kw: {"text": "ok", "session_id": "s" * 40})
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    event, body = final_event(res)
    assert event == "result" and body["trace"] == [] and body["answer"] == "ok"


def test_demo_refuses_agents_without_delegation(client, monkeypatch):
    from app.routers import registry as registry_router

    def never(*_a, **_kw):
        raise AssertionError("the demo invoked a non-delegating agent")

    monkeypatch.setattr(registry_router, "invoke_agent_text", never)
    plain = _mk_agent(name="plain", spec={"system_prompt": "s"})
    res = client.post("/api/registry/a2a-demo", json={"agent_id": plain, "question": "q"})
    # a plain JSON error before any stream opens
    assert res.status_code == 400 and res.json()["code"] == "registry.a2a_demo_unsupported"
    assert res.headers["content-type"].startswith("application/json")


def test_demo_refuses_a_missing_or_inactive_agent(client):
    res = client.post("/api/registry/a2a-demo", json={"agent_id": "nope", "question": "q"})
    assert res.status_code == 404 and res.json()["code"] == "registry.a2a_demo_agent"
    assert res.headers["content-type"].startswith("application/json")
    idle = _mk_agent(name="idle-desk", status="deploying")
    res = client.post("/api/registry/a2a-demo", json={"agent_id": idle, "question": "q"})
    assert res.status_code == 404 and res.json()["code"] == "registry.a2a_demo_agent"


def test_demo_maps_an_upstream_failure_to_the_named_error_event(client, monkeypatch):
    from botocore.exceptions import ClientError

    from app.routers import registry as registry_router

    def boom(*_a, **_kw):
        raise ClientError({"Error": {"Code": "InternalServerException", "Message": "x"},
                           "ResponseMetadata": {"HTTPStatusCode": 500}}, "InvokeAgentRuntime")

    monkeypatch.setattr(registry_router, "invoke_agent_text", boom)
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    event, body = final_event(res)
    assert event == "error" and body["code"] == "agent.upstream_error"
    assert body["message"] and body["detail"]["upstream_error"] == "InternalServerException"


def test_demo_passes_an_app_error_of_the_turn_as_its_envelope(client, monkeypatch):
    from app.core.errors import AppError
    from app.routers import registry as registry_router

    def refused(*_a, **_kw):
        raise AppError("project.budget_exhausted", "used up", detail={"x": 1}, status_code=409)

    monkeypatch.setattr(registry_router, "invoke_agent_text", refused)
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    assert final_event(res) == ("error", {"code": "project.budget_exhausted",
                                          "message": "used up", "detail": {"x": 1}})


def test_demo_names_an_unexpected_failure_instead_of_crashing(client, monkeypatch):
    from app.routers import registry as registry_router

    def broken(*_a, **_kw):
        raise ValueError("bad shape")

    monkeypatch.setattr(registry_router, "invoke_agent_text", broken)
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    event, body = final_event(res)
    assert event == "error" and body["code"] == "http.500"
    assert "ValueError" in body["message"]


def test_a_slow_turn_heartbeats_until_its_result(client, monkeypatch):
    """No sync deadline: a turn longer than it still answers, with named heartbeats
    in between so a proxy never sees a silent response."""
    from app.routers import registry as registry_router
    from app.services import chat as chat_service
    from app.services import sync_deadline

    monkeypatch.setattr(chat_service, "KEEPALIVE_SECONDS", 0.02)
    # the sync deadline no longer applies: shorter than the turn, it changes nothing
    monkeypatch.setattr(sync_deadline, "deadline_seconds", lambda: 0.01)

    def slow(agent, prompt, **kw):
        time.sleep(0.2)
        return {"text": "late", "session_id": "s" * 40, "delegation_trace": []}

    monkeypatch.setattr(registry_router, "invoke_agent_text", slow)
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    events = sse_events(res)
    beats = [d for e, d in events if e == "heartbeat"]
    assert beats and all(isinstance(b["elapsed_ms"], int) for b in beats)
    assert final_event(res)[0] == "result" and final_event(res)[1]["answer"] == "late"


def test_a_turn_past_the_hard_cap_ends_with_a_timeout_event(client, monkeypatch):
    """The cap ends the stream, not the turn: it keeps running and finishes."""
    from app.routers import registry as registry_router
    from app.services import chat as chat_service

    monkeypatch.setattr(chat_service, "KEEPALIVE_SECONDS", 0.02)
    monkeypatch.setattr(registry_router, "A2A_DEMO_MAX_WAIT_S", 0.1)
    release, finished = threading.Event(), threading.Event()

    def stuck(agent, prompt, **kw):
        release.wait(5)
        finished.set()
        return {"text": "eventually", "session_id": "s" * 40}

    monkeypatch.setattr(registry_router, "invoke_agent_text", stuck)
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    event, body = final_event(res)
    assert event == "error" and body["code"] == "invoke.timeout"
    assert body["detail"]["session_id"]
    release.set()
    assert finished.wait(5)


def test_a2a_demo_refuses_an_agent_from_another_workspace(client):
    """This is the second invoke entrance, so it owes the same workspace boundary
    as /api/agents/{id}/invoke: a foreign id reads as missing."""
    foreign = _mk_agent(name="foreign-desk", workspace_id="acct-usw1")
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": foreign, "question": "q"})
    assert res.status_code == 404
    assert res.json()["code"] == "registry.a2a_demo_agent"

