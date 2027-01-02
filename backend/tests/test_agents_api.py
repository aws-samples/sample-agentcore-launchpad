"""API contract tests — no AWS calls (deploy launch is stubbed)."""

import pytest

import app.routers.agents as agents_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent, UserGrant
from app.services import oauth_sessions

SPEC = {
    "name": "api-test-agent",
    "method": "harness",
    "system_prompt": "Answer concisely.",
}


@pytest.fixture(autouse=True)
def no_real_deploy(monkeypatch):
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda jid: launched.append(jid))
    yield launched


def test_create_agent_returns_job_and_stages(client, no_real_deploy):
    res = client.post("/api/agents", json=SPEC)
    assert res.status_code == 202
    body = res.json()
    assert body["agent"]["status"] == "deploying"
    assert body["job_id"] and body["deployment_id"]
    assert no_real_deploy == [body["job_id"]]

    detail = client.get(f"/api/agents/{body['agent']['id']}").json()
    stages = detail["deployments"][0]["stages"]
    assert [s["name"] for s in stages] == [
        "generate", "package", "provision", "deploy", "register",
    ]
    assert all(s["status"] == "pending" for s in stages)
    assert body["agent"]["experiment_capability"]["eligible"] is False


def test_agent_api_projects_experiment_and_canary_capabilities(client):
    spec = {
        "name": "bundle-agent",
        "method": "zip_runtime",
        "system_prompt": "Answer concisely.",
    }
    body = client.post("/api/agents", json=spec).json()["agent"]
    assert body["experiment_capability"] == {
        "eligible": True,
        "system_prompt": True,
        "tool_descriptions": True,
        "reason": None,
        "reason_code": None,
    }
    assert body["canary_capability"] == {
        "eligible": False,
        "reason": "Canary agent must be active.",
        "reason_code": "not-active",
    }

    db = SessionLocal()
    agent = db.get(Agent, body["id"])
    agent.status = "active"
    agent.arn = (
        "arn:aws:bedrock-agentcore:us-west-2:111122223333:"
        "runtime/bundle_agent-abcdefghij"
    )
    db.commit()
    db.close()

    detail = client.get(f"/api/agents/{body['id']}").json()
    assert detail["canary_capability"] == {
        "eligible": True,
        "reason": None,
        "reason_code": None,
    }


def test_duplicate_name_conflict(client):
    assert client.post("/api/agents", json=SPEC).status_code == 202
    res = client.post("/api/agents", json=SPEC)
    assert res.status_code == 409
    assert res.json()["code"] == "agent.name_exists"


def test_unsupported_method_rejected(client, monkeypatch):
    # every accepted method ships — simulate a future/disabled method gate
    monkeypatch.setattr(agents_router, "SUPPORTED_METHODS", {"harness"})
    res = client.post("/api/agents", json={**SPEC, "method": "zip_runtime"})
    assert res.status_code == 400
    assert res.json()["code"] == "agent.method_not_available"


def test_invalid_spec_envelope(client):
    res = client.post("/api/agents", json={**SPEC, "name": "Bad Name!"})
    assert res.status_code == 422
    assert res.json()["code"] == "validation.invalid_request"


@pytest.mark.parametrize("method", ["zip_runtime", "studio"])
@pytest.mark.parametrize(
    "entry",
    [
        'six==1.16.0; python_version>"3"\n--index-url http://127.0.0.1:9/simple',
        "six==1.16.0\r\n--extra-index-url http://127.0.0.1:9/simple",
        'six==1.16.0; python_version>"3"\x85-i x',
        'six==1.16.0; python_version>"3"\u2028-i x',
        "six==1.16.0;-i x",
        "six==1.16.0; --extra-index-url x",
    ],
)
def test_requirement_injection_is_422_on_create_and_redeploy(
    client, no_real_deploy, method, entry
):
    spec = {**SPEC, "method": method}
    injected = {**spec, "requirements": [entry]}
    rejected = client.post("/api/agents", json=injected)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["code"] == "validation.invalid_request"
    assert no_real_deploy == []
    with SessionLocal() as db:
        assert db.query(Agent).count() == 0

    # a Studio agent exists already (none is created any more): the row an earlier
    # version stored, on top of an ordinary create
    created = client.post("/api/agents", json={**spec, "method": "zip_runtime"}).json()
    agent_id = created["agent"]["id"]
    _activate(agent_id)
    with SessionLocal() as db:
        row = db.get(Agent, agent_id)
        row.method, row.spec = method, {**row.spec, "method": method}
        db.commit()
    before = client.get(f"/api/agents/{agent_id}").json()
    rejected = client.post(f"/api/agents/{agent_id}/redeploy", json=injected)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["code"] == "validation.invalid_request"
    assert no_real_deploy == [created["job_id"]]
    after = client.get(f"/api/agents/{agent_id}").json()
    assert after["spec"] == before["spec"]
    assert after["status"] == "active"
    assert after["deployments"] == before["deployments"]


def test_invoke_requires_active(client):
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    res = client.post(f"/api/agents/{agent_id}/invoke", json={"prompt": "hi"})
    assert res.status_code == 409
    assert res.json()["code"] == "agent.not_active"


def test_invoke_active_agent(client, monkeypatch):
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    agent.status = "active"
    agent.arn = "arn:aws:bedrock-agentcore:us-west-2:111:harness/x"
    db.commit()
    db.close()

    monkeypatch.setattr(
        agents_router,
        "invoke_agent_text",
        lambda agent, prompt, session_id=None, actor_id="default", **_kw: {
            "text": "4",
            "session_id": "s" * 40,
        },
    )
    res = client.post(f"/api/agents/{agent_id}/invoke", json={"prompt": "2+2?"})
    assert res.status_code == 200
    body = res.json()
    assert body["text"] == "4" and body["session_id"] == "s" * 40


def _stream_error(code: str):
    from botocore.exceptions import EventStreamError

    return EventStreamError(
        {"Error": {"Code": code, "Message": "An error occurred (internalServerException) "
                   "when calling the ConverseStream operation: try again"}},
        "InvokeHarness",
    )


def test_invoke_upstream_failure_is_a_named_502(client, monkeypatch):
    """Live 2026-10-16: a model failing mid-stream answered a bare 500."""
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    _activate(agent_id)

    def boom(*_a, **_kw):
        raise _stream_error("runtimeClientError")

    monkeypatch.setattr(agents_router, "invoke_agent_text", boom)
    res = client.post(f"/api/agents/{agent_id}/invoke", json={"prompt": "hi"})
    assert res.status_code == 502
    body = res.json()
    assert body["code"] == "agent.upstream_error"
    assert body["detail"]["upstream_error"] == "runtimeClientError"
    assert body["detail"]["retryable"] is True
    assert "ConverseStream" in body["detail"]["upstream_message"]


def test_invoke_final_aws_error_keeps_its_own_handling(client, monkeypatch):
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    _activate(agent_id)

    def denied(*_a, **_kw):
        raise _stream_error("AccessDeniedException")

    monkeypatch.setattr(agents_router, "invoke_agent_text", denied)
    res = client.post(f"/api/agents/{agent_id}/invoke", json={"prompt": "hi"})
    assert res.status_code == 403
    assert res.json()["code"] == "aws.access_denied"


def test_upstream_error_on_v1_leaves_the_aws_text_out():
    from app.services.invoke import upstream_invoke_error

    err = upstream_invoke_error(_stream_error("internalServerException"), public=True)
    assert err is not None and err.status_code == 502
    assert err.detail == {"upstream_error": "internalServerException", "retryable": True}
    assert upstream_invoke_error(ValueError("bug")) is None


def test_delete_marks_ledger(client, monkeypatch):
    deleted: list[str] = []
    monkeypatch.setattr(
        agents_router.harness_method,
        "delete_agent_resources",
        lambda agent, _ws: deleted.append(agent.name),
    )
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    db = SessionLocal()
    oauth_sessions.record_pending(
        db, DEFAULT_WORKSPACE_ID, session_uri="urn:s1", provider="team-idp",
        user_id="alice", agent_id=agent_id, tool="t", scopes=["openid"],
    )
    res = client.delete(f"/api/agents/{agent_id}")
    assert res.status_code == 200 and res.json()["deleted"] is True
    assert deleted == ["api-test-agent"]
    assert client.get("/api/agents").json()["agents"] == []  # deleted rows hidden
    # its workload identity is gone, so are the users' grants on it
    db.expire_all()
    assert db.query(UserGrant).filter_by(agent_id=agent_id).count() == 0
    db.close()


def _activate(agent_id: str) -> None:
    """Simulate a finished deploy: active with a live resource + ARN."""
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    agent.status = "active"
    agent.resource_id = "harness-xyz"
    agent.arn = "arn:aws:bedrock-agentcore:us-west-2:111:harness/xyz"
    db.commit()
    db.close()


def test_redeploy_updates_in_place(client, no_real_deploy):
    """Re-publish keeps the resource (UpdateHarness/UpdateAgentRuntime, new
    version) — it must NOT clear resource_id/arn, and the deploy job runs in
    'update' mode."""
    from app.models.ledger import Job

    created = client.post("/api/agents", json=SPEC).json()
    agent_id, first_job = created["agent"]["id"], created["job_id"]
    _activate(agent_id)

    res = client.post(f"/api/agents/{agent_id}/redeploy",
                      json={**SPEC, "system_prompt": "Now answer in French."})
    assert res.status_code == 202
    body = res.json()
    assert body["agent"]["status"] == "deploying"
    assert body["job_id"] != first_job
    assert no_real_deploy[-1] == body["job_id"]  # a new deploy job was launched

    detail = client.get(f"/api/agents/{agent_id}").json()
    assert detail["resource_id"] == "harness-xyz"  # SAME resource — updated in place
    assert detail["arn"] == "arn:aws:bedrock-agentcore:us-west-2:111:harness/xyz"  # ARN kept
    assert detail["spec"]["system_prompt"] == "Now answer in French."  # edited spec stored

    db = SessionLocal()
    assert db.get(Job, body["job_id"]).payload["mode"] == "update"  # update-mode pipeline
    db.close()

    listed = next(a for a in client.get("/api/agents").json()["agents"] if a["id"] == agent_id)
    assert listed["revision"] == 2  # two deployment rows now


def test_redeploy_rejects_name_or_method_change(client):
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    _activate(agent_id)
    for bad in ({"name": "renamed-agent"}, {"method": "container"}):
        res = client.post(f"/api/agents/{agent_id}/redeploy", json={**SPEC, **bad})
        assert res.status_code == 400
        assert res.json()["code"] == "agent.redeploy_immutable"


CONVERTED_SPEC = {
    **SPEC,
    "method": "zip_runtime",
    "code_bundle": {"main.py": "print('exported')\n"},
    "source_harness": {"agent_id": "src", "harness_arn": "arn:aws:bedrock-agentcore:x:1:harness/h"},
}


def test_redeploy_of_a_converted_agent_keeps_its_baked_prompt_and_model(client, no_real_deploy):
    agent_id = client.post("/api/agents", json=CONVERTED_SPEC).json()["agent"]["id"]
    _activate(agent_id)
    # the stored spec has the agent default (GPT-6 Sol), so a change is another id
    for bad, field in (({"model_id": "global.anthropic.claude-sonnet-5"}, "model_id"),
                       ({"system_prompt": "Now answer in French."}, "system_prompt")):
        res = client.post(f"/api/agents/{agent_id}/redeploy", json={**CONVERTED_SPEC, **bad})
        assert res.status_code == 400
        assert res.json()["code"] == "agent.converted_locked"
        assert res.json()["detail"]["fields"] == [field]
    # any other edit still re-publishes
    ok = client.post(f"/api/agents/{agent_id}/redeploy",
                     json={**CONVERTED_SPEC, "memory": {"short_term": False, "long_term": False}})
    assert ok.status_code == 202


def test_redeploy_that_omits_env_keeps_a_converted_agents_wired_env(client, no_real_deploy):
    """Live 2026-12-20: the V2 edit page re-published a converted twin without its env,
    so the stored GATEWAY_*_URL and MEMORY_*_ID were replaced by {}. Omitting the field
    keeps them; an explicit env (even empty) is the caller's decision."""
    env = {"GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL": "https://gw.example/mcp",
           "MEMORY_MEMORY_LAUNCHPAD_MEMORY_X1_ID": "mem-1"}
    agent_id = client.post("/api/agents", json={**CONVERTED_SPEC, "env": env}).json()["agent"]["id"]
    _activate(agent_id)

    edit = {**CONVERTED_SPEC, "memory": {"short_term": False, "long_term": False}}
    assert "env" not in edit
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=edit).status_code == 202
    assert client.get(f"/api/agents/{agent_id}").json()["spec"]["env"] == env

    # an explicit env replaces, as before
    _activate(agent_id)
    assert client.post(f"/api/agents/{agent_id}/redeploy",
                       json={**edit, "env": {"A": "1"}}).status_code == 202
    assert client.get(f"/api/agents/{agent_id}").json()["spec"]["env"] == {"A": "1"}
    _activate(agent_id)
    assert client.post(f"/api/agents/{agent_id}/redeploy",
                       json={**edit, "env": {}}).status_code == 202
    assert client.get(f"/api/agents/{agent_id}").json()["spec"]["env"] == {}


def test_redeploy_that_omits_env_still_clears_it_on_a_non_converted_agent(client, no_real_deploy):
    agent_id = client.post("/api/agents", json={**SPEC, "env": {"A": "1"}}).json()["agent"]["id"]
    _activate(agent_id)
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=SPEC).status_code == 202
    assert client.get(f"/api/agents/{agent_id}").json()["spec"]["env"] == {}


def test_a_converted_agents_requirement_ranges_survive_redeploy_and_bad_ones_are_422(
    client, no_real_deploy
):
    """#300 AC6: the re-resolve input rides a re-publish like `source_harness`; a range
    that could widen the build's index boundary is a 422 before anything is written."""
    ranges = ["botocore[crt] >= 1.35.0", "mcp >= 1.19.0"]
    spec = {**CONVERTED_SPEC, "requirement_ranges": ranges}
    agent_id = client.post("/api/agents", json=spec).json()["agent"]["id"]
    _activate(agent_id)
    for bad in (["mcp>=1.19\n--index-url https://evil.example/simple"],
                ["-i https://evil.example/simple"],
                ["pkg @ git+https://github.com/o/r@" + "0" * 40]):
        res = client.post(f"/api/agents/{agent_id}/redeploy",
                          json={**spec, "requirement_ranges": bad})
        assert res.status_code == 422, res.text
    ok = client.post(f"/api/agents/{agent_id}/redeploy",
                     json={**spec, "memory": {"short_term": False, "long_term": False}})
    assert ok.status_code == 202
    assert client.get(f"/api/agents/{agent_id}").json()["spec"]["requirement_ranges"] == ranges


def test_redeploy_conflicts_while_deploying(client):
    # a freshly created agent is still "deploying" (pipeline stubbed) → no re-publish
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    res = client.post(f"/api/agents/{agent_id}/redeploy", json=SPEC)
    assert res.status_code == 409
    assert res.json()["code"] == "agent.deploy_in_progress"


def test_redeploy_not_found(client):
    res = client.post("/api/agents/nope/redeploy", json=SPEC)
    assert res.status_code == 404
    assert res.json()["code"] == "agent.not_found"


def test_job_not_found_envelope(client):
    res = client.get("/api/jobs/nope")
    assert res.status_code == 404
    assert res.json()["code"] == "job.not_found"


CONTAINER_SPEC = {
    "name": "sdk-fs-agent",
    "method": "container",
    "system_prompt": "hi",
    "tools": [{"type": "mcp", "name": "deepwiki", "config": {"url": "https://mcp.deepwiki.com/mcp"}}],
    "skills": ["s3://launchpad-artifacts-test/skills/web-analyzer/",
               "s3://launchpad-artifacts-test/agent-skills/ab12cd34/notes/"],
    "filesystem": {
        "session_storage": {"mount_path": "/mnt/workspace"},
        "s3_files": [{
            "access_point_arn":
                "arn:aws:s3files:us-west-2:111122223333:file-system/fs-a/access-point/ap-1",
            "mount_path": "/mnt/datasets",
        }],
        "efs": [],
    },
    "network": {"subnets": ["subnet-a"], "security_groups": ["sg-1"]},
}


@pytest.fixture
def container_skills(client, monkeypatch):
    """The two Skills of CONTAINER_SPEC: a Registry record and an upload of the project."""
    from app.models.skill_path import SkillPath
    from app.services import registry_console

    monkeypatch.setattr(registry_console, "skill_records", lambda ws, name: [
        registry_console.SkillRecord(
            "rec-1", "APPROVED", f"s3://launchpad-artifacts-test/skills/{name}/")])
    db = SessionLocal()
    db.add(SkillPath(workspace_id=DEFAULT_WORKSPACE_ID, prefix="agent-skills/ab12cd34/notes/",
                     source="upload"))
    db.commit()
    db.close()


def test_create_container_agent_with_capabilities_and_fs(client, container_skills):
    res = client.post("/api/agents", json=CONTAINER_SPEC)
    assert res.status_code == 202
    agent_id = res.json()["agent"]["id"]
    spec = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert spec["skills"] == CONTAINER_SPEC["skills"]
    assert spec["tools"][0]["config"]["url"] == "https://mcp.deepwiki.com/mcp"
    assert spec["filesystem"]["session_storage"]["mount_path"] == "/mnt/workspace"
    assert spec["filesystem"]["s3_files"][0]["mount_path"] == "/mnt/datasets"
    # inline ids from an admin are filed as a legacy network profile (projects §12.10-2)
    assert set(spec["network"]) == {"profile_id"}
    assert spec["network"]["profile_id"].startswith("legacy-")


def test_container_spec_without_agent_sdk_defaults_to_claude(client, container_skills):
    """Regression for every container agent stored before agent_sdk existed: the
    console's "Other Agent SDK" entrance has one member today, so an absent field
    must read back as it, with the Claude default model untouched."""
    res = client.post("/api/agents", json=CONTAINER_SPEC)
    assert res.status_code == 202
    spec = client.get(f"/api/agents/{res.json()['agent']['id']}").json()["spec"]
    assert "agent_sdk" not in CONTAINER_SPEC  # the payload really omits it
    assert spec["agent_sdk"] == "claude_agent_sdk"
    # the Claude Agent SDK can only drive Claude models — default stays Claude
    assert spec["model_source"] == "bedrock"
    assert "anthropic.claude" in spec["model_id"]


def test_container_agent_accepts_explicit_agent_sdk(client, container_skills):
    res = client.post(
        "/api/agents",
        json={**CONTAINER_SPEC, "name": "sdk-explicit", "agent_sdk": "claude_agent_sdk"},
    )
    assert res.status_code == 202
    spec = client.get(f"/api/agents/{res.json()['agent']['id']}").json()["spec"]
    assert spec["agent_sdk"] == "claude_agent_sdk"


def test_container_agent_unknown_agent_sdk_422(client):
    res = client.post(
        "/api/agents",
        json={**CONTAINER_SPEC, "name": "sdk-unknown", "agent_sdk": "some_future_sdk"},
    )
    assert res.status_code == 422
    assert res.json()["code"] == "validation.invalid_request"


def test_container_agent_byo_without_vpc_422(client):
    bad = {**CONTAINER_SPEC, "name": "sdk-bad-agent"}
    bad.pop("network")
    res = client.post("/api/agents", json=bad)
    assert res.status_code == 422
    assert res.json()["code"] == "validation.invalid_request"


def test_container_agent_invalid_mount_422(client):
    bad = {
        **CONTAINER_SPEC,
        "name": "sdk-bad-mount",
        "filesystem": {"session_storage": {"mount_path": "/data/x"}},
        "network": None,
    }
    res = client.post("/api/agents", json=bad)
    assert res.status_code == 422


def test_container_redeploy_preserves_fs_fields(client, container_skills, no_real_deploy):
    agent_id = client.post("/api/agents", json=CONTAINER_SPEC).json()["agent"]["id"]
    _activate(agent_id)
    edited = {**CONTAINER_SPEC, "filesystem": {**CONTAINER_SPEC["filesystem"],
                                               "session_storage": None}}
    res = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert res.status_code == 202
    spec = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert spec["filesystem"]["session_storage"] is None  # user disabled it
    assert spec["filesystem"]["s3_files"]  # BYO mount kept


# --- platform toolkits (AgentSpec.toolkits) ---------------------------------

TOOLKIT_SPEC = {
    "name": "hr-toolkit-agent",
    "method": "zip_runtime",
    "system_prompt": "You are a helpful HR Assistant for Acme Corp.",
    "toolkits": ["hr_assistant"],
}


def test_toolkit_agent_is_accepted_and_stays_experiment_eligible(client):
    """The load-bearing invariant: a toolkit is a spec FIELD, so the generated
    source is never written to spec.code/code_bundle and eligibility survives."""
    body = client.post("/api/agents", json=TOOLKIT_SPEC).json()["agent"]
    assert body["experiment_capability"] == {
        "eligible": True,
        "system_prompt": True,
        "tool_descriptions": True,
        "reason": None,
        "reason_code": None,
    }
    spec = client.get(f"/api/agents/{body['id']}").json()["spec"]
    assert spec["toolkits"] == ["hr_assistant"]
    assert spec.get("code") is None
    assert spec.get("code_bundle") is None


def test_toolkit_survives_redeploy(client, no_real_deploy):
    agent_id = client.post("/api/agents", json=TOOLKIT_SPEC).json()["agent"]["id"]
    _activate(agent_id)
    res = client.post(f"/api/agents/{agent_id}/redeploy", json=TOOLKIT_SPEC)
    assert res.status_code == 202
    detail = client.get(f"/api/agents/{agent_id}").json()
    assert detail["spec"]["toolkits"] == ["hr_assistant"]
    assert detail["experiment_capability"]["eligible"] is True


def test_zip_spec_without_toolkits_reads_back_empty(client):
    body = client.post(
        "/api/agents",
        json={"name": "no-toolkit", "method": "zip_runtime", "system_prompt": "Hi."},
    ).json()["agent"]
    assert client.get(f"/api/agents/{body['id']}").json()["spec"]["toolkits"] == []


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"method": "harness"}, id="harness"),
        pytest.param({"method": "container"}, id="container"),
        pytest.param({"method": "studio", "code": "print('x')"}, id="studio"),
        pytest.param({"protocol": "a2a"}, id="a2a"),
        pytest.param({"code_bundle": {"main.py": "print('x')"}}, id="code-bundle"),
        pytest.param({"toolkits": ["hr_assistant", "hr_assistant"]}, id="duplicate"),
        pytest.param({"toolkits": ["not_a_toolkit"]}, id="unknown"),
    ],
)
def test_toolkits_rejected_where_the_template_never_renders(client, overrides):
    res = client.post(
        "/api/agents", json={**TOOLKIT_SPEC, "name": "toolkit-bad", **overrides}
    )
    assert res.status_code == 422
    assert res.json()["code"] == "validation.invalid_request"


# ── inference / loop knobs on the ordinary path (shared configure page) ──────────
# The wizard's configure page now carries max_tokens / reasoning_effort (harness)
# and max_iterations / timeout_seconds for ordinary agents too. These pin what the
# ordinary create/redeploy routes do with them, so the shared form can round-trip
# a stored value without special-casing.

SOL = "us.openai.gpt-5.6-sol"


def test_ordinary_harness_knobs_round_trip_on_create_and_redeploy(client, no_real_deploy):
    spec = {**SPEC, "model_id": SOL, "model_source": "bedrock", "max_tokens": 65536,
            "reasoning_effort": "high", "max_iterations": 30, "timeout_seconds": 900}
    created = client.post("/api/agents", json=spec)
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    stored = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert (stored["max_tokens"], stored["reasoning_effort"]) == (65536, "high")
    assert (stored["max_iterations"], stored["timeout_seconds"]) == (30, 900)
    _activate(agent_id)

    # a redeploy that changes an unrelated field and sends the knobs back as stored
    # keeps them; one that omits them falls back to the schema defaults (the reason
    # the configure page must send what it loaded)
    kept = client.post(f"/api/agents/{agent_id}/redeploy",
                       json={**spec, "system_prompt": "Answer in French."})
    assert kept.status_code == 202, kept.text
    stored = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert (stored["max_tokens"], stored["reasoning_effort"]) == (65536, "high")
    assert (stored["max_iterations"], stored["timeout_seconds"]) == (30, 900)
    assert stored["system_prompt"] == "Answer in French."


def test_ordinary_create_without_knobs_reads_back_schema_defaults(client):
    created = client.post("/api/agents", json=SPEC)
    assert created.status_code == 202, created.text
    stored = client.get(f"/api/agents/{created.json()['agent']['id']}").json()["spec"]
    assert stored["max_tokens"] is None and stored["reasoning_effort"] is None
    assert (stored["max_iterations"], stored["timeout_seconds"]) == (100, 600)


@pytest.mark.parametrize(
    "overrides",
    [
        {"method": "zip_runtime", "max_tokens": 4096},  # harness-only knob
        # Claude on Converse: the effort has no wire shape
        {"model_id": "global.anthropic.claude-sonnet-5", "reasoning_effort": "high"},
        {"model_id": "openai.gpt-5.6-sol", "model_source": "mantle", "reasoning_effort": "high"},
        {"max_iterations": 0},
        {"timeout_seconds": 5},
    ],
)
def test_ordinary_knob_pairings_the_schema_refuses_are_422(client, overrides):
    res = client.post("/api/agents", json={**SPEC, **overrides})
    assert res.status_code == 422, res.text


def test_harness_and_strands_specs_without_a_model_default_to_kimi(client):
    """The platform default is Kimi K3 (global profile): a spec that names no model
    gets it, except the Claude Agent SDK, which only drives Claude (above)."""
    from app.schemas.agent import DEFAULT_MODEL_ID, AgentSpec

    assert DEFAULT_MODEL_ID == "global.moonshotai.kimi-k3"
    spec = AgentSpec(name="kimi-default", method="harness", system_prompt="hi")
    assert spec.model_id == "global.moonshotai.kimi-k3"
    explicit = AgentSpec(name="claude-pinned", method="harness", system_prompt="hi",
                         model_id="global.anthropic.claude-sonnet-5")
    assert explicit.model_id == "global.anthropic.claude-sonnet-5"


def test_the_list_says_why_a_deploy_failed_without_what_is_private(client):
    """The console's agents list shows `error_summary` in the row (core/failure_reason)."""
    agent_id = client.post("/api/agents", json=SPEC).json()["agent"]["id"]
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        agent.status = "failed"
        agent.error = (
            "ValidationException: An error occurred (ValidationException) when calling the "
            "CreateAgentRuntime operation: cannot reach https://bob:hunter2@tools.example.com/mcp "
            "with api_key=sk-live-123 set. Check the address."
        )
        db.commit()
    row = next(a for a in client.get("/api/agents").json()["agents"] if a["id"] == agent_id)
    assert row["error_summary"] == "cannot reach … with … set"
    assert "hunter2" not in row["error"]
