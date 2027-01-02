"""The Strands Studio canvas is retired: no new agent, no local execution, no AI fix — and
every agent built with it keeps working from its stored code.

Existing agents are rows an earlier version wrote, so the tests insert them directly.
Per-stage behaviour of the method (package, skills, IAM, canary mint, attachments) has its
own tests; here is the console and /v1 surface around such a row.
"""

import json
from pathlib import Path

import pytest

import app.routers.agents as agents_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.dlc import releases
from app.models.ledger import Agent, Job, SpecSnapshot
from app.schemas.agent import AgentSpec
from app.services import snapshots
from tests.conftest import TEST_PROJECT
from tests.outside import allow_outside

CODE = (Path(__file__).parent / "fixtures" / "studio_generated"
        / "agent-with-tools.py.txt").read_text(encoding="utf-8")
FLOW = {
    "nodes": [
        {"id": "n1", "type": "agent", "position": {"x": 1, "y": 2},
         "data": {"label": "Agent", "modelProvider": "AWS Bedrock", "apiKey": ""}},
        {"id": "n2", "type": "input", "position": {"x": 0, "y": 0}, "data": {}},
    ],
    "edges": [{"id": "e", "source": "n2", "target": "n1"}],
    "graphMode": False,
}
ARN = "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/flow_agent-abcdefghij"


@pytest.fixture(autouse=True)
def launched(monkeypatch):
    jobs: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", jobs.append)
    return jobs


@pytest.fixture
def studio_agent() -> str:
    spec = AgentSpec(
        name="flow-agent", method="studio", system_prompt="You are a flow.", code=CODE,
        studio_flow=FLOW, requirements=["strands-agents[openai]==1.68.0"],
        env={"OPENAI_API_KEY": "k"}, memory={"short_term": False, "long_term": False},
    ).model_dump()
    with SessionLocal() as db:
        row = Agent(workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT,
                    name="flow-agent", method="studio", status="active", arn=ARN,
                    resource_id="flow_agent-abcdefghij", version="1", spec=spec)
        db.add(row)
        db.flush()
        snapshots.record_snapshot(db, row)
        db.commit()
        return row.id


def _spec(agent_id: str) -> dict:
    with SessionLocal() as db:
        return db.get(Agent, agent_id).spec


# ── removed ─────────────────────────────────────────────────────────────────


def test_a_new_studio_agent_is_refused_before_anything_is_written(client, launched):
    res = client.post("/api/agents", json={
        "name": "new-flow", "method": "studio", "system_prompt": "x",
        "code": CODE, "studio_flow": FLOW,
    })
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "agent.studio_retired"
    assert body["detail"] == {"method": "studio", "use": ["zip_runtime", "byoc", "harness"]}
    for method in body["detail"]["use"]:
        assert method in agents_router.SUPPORTED_METHODS
        assert method in body["message"]
    assert launched == []
    with SessionLocal() as db:
        assert db.query(Agent).count() == 0
        assert db.query(Job).count() == 0


def test_the_refusal_has_copy_that_names_the_alternatives_in_both_languages():
    locales = Path(__file__).resolve().parents[2] / "frontend" / "src" / "locales"
    for lang, words in (("en", ("Strands", "own code", "Harness")),
                        ("zh-CN", ("Strands", "自带代码", "Harness"))):
        tree = json.loads((locales / lang / "common.json").read_text(encoding="utf-8"))
        copy = tree["apiErrors"]["agent.studio_retired"]
        assert all(word in copy for word in words), (lang, copy)


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/execute"),
    ("POST", "/api/execute/stream"),
    ("POST", "/api/fix-code/stream"),
    ("GET", "/api/generate-code/status"),
    ("GET", "/api/conversations"),
    ("POST", "/api/conversations"),
    ("GET", "/api/conversations/abc"),
    ("DELETE", "/api/conversations/abc"),
    ("PUT", "/api/conversations/abc/code"),
    ("GET", "/api/conversations/abc/messages"),
    ("POST", "/api/conversations/abc/messages"),
    ("POST", "/api/conversations/abc/messages/stream"),
])
def test_the_local_execution_and_ai_fix_routes_are_gone(client, method, path):
    body = {"code": "print(1)", "generated_code": "print(1)", "message": "hi", "error": "e",
            "flow_data": {"nodes": [], "edges": []}}
    res = client.request(method, path, json=None if method in ("GET", "DELETE") else body)
    assert res.status_code == 404, res.text


# ── kept ────────────────────────────────────────────────────────────────────


def test_list_and_detail_still_read_the_stored_flow_and_code(client, studio_agent):
    row = next(a for a in client.get("/api/agents").json()["agents"] if a["id"] == studio_agent)
    assert row["method"] == "studio"
    detail = client.get(f"/api/agents/{studio_agent}").json()
    assert detail["spec"]["code"] == CODE
    assert detail["spec"]["studio_flow"] == FLOW
    assert detail["invoke_capability"]["eligible"] is True
    assert detail["canary_capability"]["eligible"] is True


def test_chat_and_v1_invoke_and_list_it(client, studio_agent, monkeypatch):
    seen = []

    def answer(agent, prompt, **_kw):
        seen.append((agent.method, prompt))
        return {"text": "ok", "session_id": "s" * 40}

    import app.routers.public_api as public_api

    monkeypatch.setattr(agents_router, "invoke_agent_text", answer)
    monkeypatch.setattr(public_api, "invoke_agent_text", answer)
    res = client.post(f"/api/agents/{studio_agent}/invoke", json={"prompt": "hi"})
    assert res.status_code == 200 and res.json()["text"] == "ok"
    key = client.post("/api/apikeys", json={"name": "k"}).json()["key"]
    headers = {"X-Api-Key": key}
    allow_outside(studio_agent)  # its code is not known to run no commands
    listed = client.get("/v1/agents", headers=headers).json()["agents"]
    assert [(a["id"], a["method"]) for a in listed] == [(studio_agent, "studio")]
    res = client.post(f"/v1/agents/{studio_agent}/invoke", json={"prompt": "yo"}, headers=headers)
    assert res.status_code == 200, res.text
    assert seen == [("studio", "hi"), ("studio", "yo")]


def test_redeploy_without_a_code_change_keeps_code_flow_and_env(client, studio_agent, launched):
    """What an API client sends: the spec it read, with the key it holds itself."""
    stored = _spec(studio_agent)
    spec = client.get(f"/api/agents/{studio_agent}").json()["spec"]
    spec["env"] = stored["env"]
    res = client.post(f"/api/agents/{studio_agent}/redeploy", json=spec)
    assert res.status_code == 202, res.text
    assert launched == [res.json()["job_id"]]
    assert _spec(studio_agent) == stored
    from app.deployer.zip_runtime import _generate_code

    code, source = _generate_code(AgentSpec(**_spec(studio_agent)))
    assert source == "studio artifact (adapted)" and "@app.entrypoint" in code


def test_a_setting_outside_the_canvas_still_changes(client, studio_agent):
    spec = {**_spec(studio_agent), "env": {"OPENAI_API_KEY": "rotated"},
            "display_name": "Flow"}
    res = client.post(f"/api/agents/{studio_agent}/redeploy", json=spec)
    assert res.status_code == 202, res.text
    stored = _spec(studio_agent)
    assert stored["env"] == {"OPENAI_API_KEY": "rotated"}
    assert stored["display_name"] == "Flow"
    assert stored["code"] == CODE and stored["studio_flow"] == FLOW


def test_inbound_auth_switch_and_rollback_republish_it(client, studio_agent, monkeypatch):
    res = client.post(f"/api/agents/{studio_agent}/inbound-auth",
                      json={"inbound_auth": {"mode": "iam"}})
    assert res.status_code == 202, res.text
    assert _spec(studio_agent)["inbound_auth"]["mode"] == "iam"
    with SessionLocal() as db:
        db.get(Agent, studio_agent).status = "active"
        db.commit()
    res = client.post(f"/api/agents/{studio_agent}/snapshots/1/rollback")
    assert res.status_code == 202, res.text
    assert _spec(studio_agent)["inbound_auth"] is None
    assert _spec(studio_agent)["code"] == CODE
    with SessionLocal() as db:
        assert db.query(SpecSnapshot).filter_by(agent_id=studio_agent).count() == 3


def test_it_stays_gateable_and_evaluable(studio_agent):
    from app.evaluation.service import EVAL_SUPPORTED_METHODS

    assert "studio" in releases.GATEABLE_METHODS
    assert "studio" in EVAL_SUPPORTED_METHODS


def test_delete_still_tears_the_runtime_down(client, studio_agent, monkeypatch):
    torn = []
    monkeypatch.setattr(agents_router, "_delete_agent_resources",
                        lambda agent, _ws: bool(torn.append(agent.method)) or True)
    res = client.delete(f"/api/agents/{studio_agent}")
    assert res.status_code == 200 and res.json()["aws_resource_deleted"] is True
    assert torn == ["studio"]


def test_its_name_is_free_for_a_code_agent_after_the_delete(client, studio_agent, monkeypatch):
    """The way forward the console names: the same name, rebuilt as generated Strands."""
    monkeypatch.setattr(agents_router, "_delete_agent_resources", lambda *_: True)
    body = {"name": "flow-agent", "method": "zip_runtime", "system_prompt": "x"}
    assert client.post("/api/agents", json=body).status_code == 409
    client.delete(f"/api/agents/{studio_agent}")
    assert client.post("/api/agents", json=body).status_code == 202
