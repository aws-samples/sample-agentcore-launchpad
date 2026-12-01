"""A2A demo route: a delegating agent through the shared invoke chain."""

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent
from tests.conftest import TEST_PROJECT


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
    assert res.status_code == 200, res.text
    body = res.json()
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
    assert res.status_code == 200, res.text
    assert res.json()["trace"] == [] and res.json()["answer"] == "ok"


def test_demo_refuses_agents_without_delegation(client, monkeypatch):
    from app.routers import registry as registry_router

    def never(*_a, **_kw):
        raise AssertionError("the demo invoked a non-delegating agent")

    monkeypatch.setattr(registry_router, "invoke_agent_text", never)
    plain = _mk_agent(name="plain", spec={"system_prompt": "s"})
    res = client.post("/api/registry/a2a-demo", json={"agent_id": plain, "question": "q"})
    assert res.status_code == 400 and res.json()["code"] == "registry.a2a_demo_unsupported"


def test_demo_refuses_a_missing_or_inactive_agent(client):
    res = client.post("/api/registry/a2a-demo", json={"agent_id": "nope", "question": "q"})
    assert res.status_code == 404 and res.json()["code"] == "registry.a2a_demo_agent"
    idle = _mk_agent(name="idle-desk", status="deploying")
    res = client.post("/api/registry/a2a-demo", json={"agent_id": idle, "question": "q"})
    assert res.status_code == 404 and res.json()["code"] == "registry.a2a_demo_agent"


def test_demo_maps_an_upstream_failure_to_the_named_502(client, monkeypatch):
    from botocore.exceptions import ClientError

    from app.routers import registry as registry_router

    def boom(*_a, **_kw):
        raise ClientError({"Error": {"Code": "InternalServerException", "Message": "x"},
                           "ResponseMetadata": {"HTTPStatusCode": 500}}, "InvokeAgentRuntime")

    monkeypatch.setattr(registry_router, "invoke_agent_text", boom)
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": _mk_agent(), "question": "q"})
    assert res.status_code == 502 and res.json()["code"] == "agent.upstream_error"


def test_a2a_demo_refuses_an_agent_from_another_workspace(client):
    """This is the second invoke entrance, so it owes the same workspace boundary
    as /api/agents/{id}/invoke: a foreign id reads as missing."""
    foreign = _mk_agent(name="foreign-desk", workspace_id="acct-usw1")
    res = client.post("/api/registry/a2a-demo",
                      json={"agent_id": foreign, "question": "q"})
    assert res.status_code == 404
    assert res.json()["code"] == "registry.a2a_demo_agent"

