"""The platform-authenticated user of a turn (``launchpad_user``) reaches an agent that
calls other agents (Agent tools / Delegation), and only from the console entrances
that authenticated it: console Chat, ``POST /api/agents/{id}/invoke`` and the A2A
demo. ``/v1`` never sends it, and an agent that calls no other agent gets no new
payload key. The call core then names the Specialist's runtime user from it, never
from the client-chosen actor."""

import io
import json

import pytest

from app.core.db import SessionLocal
from app.models.ledger import Agent
from app.routers import agents as agents_router
from app.routers import chat as chat_router
from app.routers import registry as registry_router
from app.routers.auth import Identity
from app.services import invoke
from app.services.agentcore.runtime import _invoke_payload
from app.services.api_keys import reset_rate_limits
from tests.test_chat_api import make_active_agent
from tests.test_strands_builder_sb2 import SSE, FakeRuntime, _load, _spec

ARN = "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/helper_ab12cd-XyZ0123456"
AGENT_TOOLS = [{"agent_id": "a1", "tool_name": "ask_helper", "description": "Ask the helper.",
                "runtime_arn": ARN, "runtime_user": True}]
ANSWER = (b'data: {"event": "delta", "text": "ok"}\n\n'
          b'data: {"event": "complete", "result": "ok"}\n\n')


class FakeData:
    """The bedrock-agentcore data client the invoke chain builds."""

    def __init__(self):
        self.calls: list[dict] = []

    def invoke_agent_runtime(self, **params):
        self.calls.append(params)
        return {"contentType": "text/event-stream", "response": io.BytesIO(ANSWER)}

    def payload(self, index: int = -1) -> dict:
        return json.loads(self.calls[index]["payload"])


@pytest.fixture
def data(monkeypatch):
    fake = FakeData()
    monkeypatch.setattr(invoke, "data_client", lambda ws: fake)
    monkeypatch.setattr(invoke, "heartbeat_data_client", lambda ws: fake)
    return fake


def _agent(spec: dict) -> str:
    agent_id = make_active_agent(name=spec["name"])
    db = SessionLocal()
    try:
        db.get(Agent, agent_id).spec = spec
        db.commit()
    finally:
        db.close()
    return agent_id


def _router(name: str = "router") -> str:
    return _agent({"name": name, "method": "zip_runtime", "agent_tools": AGENT_TOOLS})


def _as(monkeypatch, module, username: str) -> None:
    monkeypatch.setattr(module, "require_identity",
                        lambda request, *a, **k: Identity(username=username, role="member"))


def _specialist_runtime_user(payload: dict, tmp_path, monkeypatch, router_id: str) -> str:
    """Feed the router's received payload to the generated call core: the
    ``runtimeUserId`` its Agent tool then sends to the Specialist."""
    monkeypatch.setenv("LAUNCHPAD_AGENT_ID", router_id)
    module = _load(_spec(agent_tools=AGENT_TOOLS), tmp_path, monkeypatch, "router_main")
    specialist = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(module, "_launchpad_runtime_client", lambda: specialist)
    module.launchpad_turn_state(payload, "s")
    module.launchpad_call_agent(module.AGENT_TOOL_SPECS[0], "x")
    return specialist.calls[0]["runtimeUserId"]


# ── the payload ──────────────────────────────────────────────────────────────────


def test_the_payload_carries_the_user_only_when_given():
    assert "launchpad_user" not in json.loads(_invoke_payload("hi", "a"))
    body = json.loads(_invoke_payload("hi", "a", delegated_user="bob"))
    assert body["launchpad_user"] == "bob"


# ── the entrances ────────────────────────────────────────────────────────────────


def test_console_invoke_names_the_member_never_the_client_actor(
    client, data, monkeypatch, tmp_path
):
    _as(monkeypatch, agents_router, "bob")
    router_id = _router()
    res = client.post(f"/api/agents/{router_id}/invoke",
                      json={"prompt": "hi", "actor_id": "alice"})
    assert res.status_code == 200, res.text
    sent = data.payload()
    assert sent["actor_id"] == f"{router_id}__alice"  # memory keeps the client's actor
    assert sent["launchpad_user"] == "bob"
    assert _specialist_runtime_user(sent, tmp_path, monkeypatch, router_id) == "bob"


def test_v1_sends_no_user_and_the_core_falls_back_to_the_unstripped_actor(
    client, data, monkeypatch, tmp_path
):
    reset_rate_limits()
    # an outside caller reaches an agent whose tools the platform knows, and that run no commands
    helper = _agent({"name": "helper", "method": "zip_runtime"})
    router_id = _agent({"name": "v1-router", "method": "zip_runtime",
                        "agent_tools": [{**AGENT_TOOLS[0], "agent_id": helper}]})
    minted = client.post("/api/apikeys", json={"name": "k"})
    assert minted.status_code == 201, minted.text
    res = client.post(f"/v1/agents/{router_id}/invoke",
                      headers={"X-Api-Key": minted.json()["key"]},
                      json={"prompt": "hi", "actor_id": "alice"})
    assert res.status_code == 200, res.text
    sent = data.payload()
    assert "launchpad_user" not in sent
    assert _specialist_runtime_user(sent, tmp_path, monkeypatch, router_id) == (
        f"{router_id}__alice")
    reset_rate_limits()


def test_console_chat_sends_the_signed_in_user(client, data, monkeypatch):
    _as(monkeypatch, chat_router, "carol")
    router_id = _router("chat-router")
    res = client.post(f"/api/chat/{router_id}", json={"prompt": "hi"})
    assert res.status_code == 200 and '"ok"' in res.text, res.text
    assert data.payload()["launchpad_user"] == "carol"


def test_an_agent_calling_no_other_agent_gets_no_new_key(client, data, monkeypatch):
    _as(monkeypatch, agents_router, "bob")
    _as(monkeypatch, chat_router, "bob")
    plain = _agent({"name": "plain", "method": "zip_runtime"})
    assert client.post(f"/api/agents/{plain}/invoke", json={"prompt": "hi"}).status_code == 200
    assert client.post(f"/api/chat/{plain}", json={"prompt": "hi"}).status_code == 200
    assert len(data.calls) == 2
    assert all("launchpad_user" not in json.loads(c["payload"]) for c in data.calls)


def test_a_delegating_agent_gets_the_user_too(client, data, monkeypatch):
    _as(monkeypatch, agents_router, "bob")
    router_id = _agent({"name": "delegator", "method": "zip_runtime",
                        "delegation": {"allow": []}})
    assert client.post(f"/api/agents/{router_id}/invoke",
                       json={"prompt": "hi"}).status_code == 200
    assert data.payload()["launchpad_user"] == "bob"


def test_a_machine_caller_never_sends_it_even_if_asked(data):
    db = SessionLocal()
    try:
        agent = db.get(Agent, _router("machine-router"))
    finally:
        db.close()
    invoke.invoke_agent_text(agent, "hi", console_user=False, delegated_user="bob")
    assert "launchpad_user" not in data.payload()


def test_the_a2a_demo_sends_the_signed_in_user(client, monkeypatch):
    _as(monkeypatch, registry_router, "dave")
    seen: dict = {}

    def fake_invoke(agent, prompt, **kw):
        seen.update(kw)
        return {"text": "ok", "session_id": "s" * 40}

    monkeypatch.setattr(registry_router, "invoke_agent_text", fake_invoke)
    router_id = _agent({"name": "front-desk", "method": "zip_runtime", "protocol": "http",
                        "delegation": {"allow": []}})
    res = client.post("/api/registry/a2a-demo", json={"agent_id": router_id, "question": "q"})
    assert res.status_code == 200, res.text
    assert "event: result" in res.text, res.text  # the SSE stream's one final frame
    assert seen["delegated_user"] == "dave"
