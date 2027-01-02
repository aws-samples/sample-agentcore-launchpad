"""Who reads the values set in an agent's spec and the whole of a failed deploy
(``services/spec_view``), asked over HTTP by signed-in people of every role.

One agent holds a different value everywhere a credential can be written, and its failed
deploy quotes some of them. Whoever may not deploy it reads none of them from any ``GET``
route; whoever may reads them, and can send back what they read without losing one."""

import json
import re
import socket
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.routers.agents as agents_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.evaluation.models import EvalRun
from app.models.assistant import AssistantConversation, AssistantProposal
from app.models.ledger import (
    Agent,
    Deployment,
    Job,
    Promotion,
    ReleaseBundle,
    SpecSnapshot,
    User,
    Workspace,
)
from app.models.projects import ProjectMember
from app.optimization.models import Experiment, RuntimeCanary
from app.services import aws_clients, snapshots, visibility
from tests.test_project_scope import _login, _member_of, _project, _user, app  # noqa: F401
from tests.test_projects_api import _admin

HIDDEN = "******"
ENV = {"API_TOKEN": "fake-env-token-1", "REGION_HINT": "fake-plain-value-2", "EMPTY": ""}
HEADER, QUERY, ARG = "fake-header-value-3", "key=fake-query-value-4", "fake-arg-value-5"
SHAPED = "sk-fakeshaped1234567890"  # in an error only: known by its shape
AWS = "aws_secret_access_key=fakeawssecret6"
VALUES = [ENV["API_TOKEN"], ENV["REGION_HINT"], HEADER, "fake-query-value-4", ARG]
SECRETS = [ENV["API_TOKEN"], HEADER, SHAPED, "fakeawssecret6"]
ARN = "arn:aws:iam::111122223333:role/deployer"
ERROR = (f"ClientError: An error occurred (AccessDeniedException) when calling the "
         f"CreateAgentRuntime operation: {ARN} is not authorized to perform: iam:PassRole. "
         f"Sent {ENV['API_TOKEN']} {ENV['REGION_HINT']} {HEADER} {SHAPED} {AWS}")
# the sentence an operator needs; both forms keep it
NEEDED = "is not authorized to perform: iam:PassRole"


def _spec(name="team-agent", method="byoc", **fields):
    return {
        "name": name, "method": method, "model_id": "m", "system_prompt": "hi",
        "env": dict(ENV),
        "tools": [{"type": "rest", "name": "orders", "config": {
            "url": f"https://orders.example.test/v1?{QUERY}", "method": "GET",
            "headers": {"X-Api-Key": HEADER}}}],
        "mcp": {"target_name": "t", "stdio_wrapper": {
            "command": "npx", "args": ["-y", "server", "--api-key", ARG]}},
        **fields,
    }


def _seed(pid: str, prefix: str = "a", *, created_by=None, system_key=None, **agent_fields):
    """The agent with everything that repeats its spec or its failure."""
    stage = [{"name": "deploy", "status": "failed", "detail": ERROR}]
    log = "\n".join(json.dumps({"stage": "deploy", "level": level, "msg": ERROR, "ts": "t"})
                    for level in ("error", "debug"))
    spec = _spec(f"{prefix}-agent", **agent_fields.pop("spec", {}))
    a = f"{prefix}1"
    with SessionLocal() as db, project_context(pid):
        agent = Agent(id=a, name=spec["name"], method=spec["method"], spec=spec, status="failed",
                      error=ERROR, resource_id="r-1", version="2", created_by=created_by,
                      system_key=system_key, workspace_id=DEFAULT_WORKSPACE_ID, **agent_fields)
        db.add(agent)
        db.flush()
        if system_key:
            agent.project_id = None
        snapshots.record_snapshot(db, agent)
        agent.spec = {**spec, "env": {**ENV, "API_TOKEN": "fake-env-token-1b", "NEW": "n-value-7"}}
        db.flush()
        snapshots.record_snapshot(db, agent)
        agent.spec = spec
        db.add(Job(id=f"{prefix}-job", type="deploy", status="failed", error=ERROR, log=log,
                   payload={"agent_id": a}, workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        db.add(Deployment(id=f"{prefix}-dep", agent_id=a, job_id=f"{prefix}-job", status="failed",
                          stages=stage, workspace_id=DEFAULT_WORKSPACE_ID))
        db.add(Agent(id=f"{prefix}2", name=f"{prefix}-agent-rt", method="zip_runtime",
                     status="failed", error=ERROR, workspace_id=DEFAULT_WORKSPACE_ID,
                     created_by=created_by,
                     spec={**spec, "source_harness": {"agent_id": a}}))
        db.add(ReleaseBundle(id=f"{prefix}-bundle", agent_id=a, agent_name=spec["name"],
                             method=spec["method"], digest=prefix * 32, spec=spec, artifact={},
                             workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        db.add(Promotion(id=f"{prefix}-promotion", bundle_id=f"{prefix}-bundle", status="failed",
                         target_workspace_id=DEFAULT_WORKSPACE_ID, error=ERROR, stages=stage,
                         job_id=f"{prefix}-job", workspace_id=DEFAULT_WORKSPACE_ID))
        db.add(RuntimeCanary(
            id=f"{prefix}-canary", name="c", champion_agent_id=a, champion_agent_name="x",
            challenger_agent_id=a, challenger_agent_name="x", error=ERROR,
            artifacts={"edited_spec": spec, "rounds": [{"error": ERROR}]},
            workspace_id=DEFAULT_WORKSPACE_ID))
        db.add(Experiment(id=f"{prefix}-exp", name="e", agent_id=a, agent_name="x", error=ERROR,
                          artifacts={"promote": {"edited_spec": spec, "error": ERROR}},
                          workspace_id=DEFAULT_WORKSPACE_ID))
        db.add(EvalRun(id=f"{prefix}-run", agent_id=a, agent_name=spec["name"], mode="evaluators",
                       evaluators=[], status="failed", workspace_id=DEFAULT_WORKSPACE_ID,
                       error=f"InvokeError: the agent answered {SHAPED} {AWS}"))
        db.commit()
    return a


@pytest.fixture
def world(app, monkeypatch):  # noqa: F811
    """Two business projects in one workspace. Everybody below is a member of shop, but for
    ola, who works in the other one."""
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", launched.append)
    admin = _admin(app)
    _project("shop")
    _project("truck")
    people = {}
    for name, pid, role in (
        ("dev", "shop", "developer"), ("owner", "shop", "project_owner"),
        ("viewer", "shop", "viewer"), ("biz", "shop", "biz_owner"), ("ops", "shop", "release_ops"),
        ("ola", "truck", "developer"),
    ):
        _member_of(pid, _user(name, grant=False), role)
        people[name] = _login(app, name)
        people[name].headers["X-Project"] = pid
    admin.headers["X-Project"] = "shop"
    return SimpleNamespace(admin=admin, launched=launched, app=app, agent=_seed("shop"), **people)


def _get(client, url):
    response = client.get(url)
    assert response.status_code == 200, (url, response.text)
    return response


def _stored(agent_id="a1"):
    with SessionLocal() as db, project_context(None):
        return db.get(Agent, agent_id).spec


# ── who reads what ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["dev", "owner", "admin"])
def test_whoever_may_deploy_reads_the_values_and_the_whole_error(world, who):
    client = getattr(world, who)
    for agent in (_get(client, "/api/agents/a1").json(),
                  next(a for a in _get(client, "/api/agents").json()["agents"]
                       if a["id"] == "a1")):
        assert agent["spec"]["env"] == ENV
        assert agent["spec"]["tools"] == _spec()["tools"]
        assert agent["spec"]["mcp"]["stdio_wrapper"]["args"][-1] == ARG
        assert agent["details_hidden"] is False
        assert NEEDED in agent["error"] and ARN in agent["error"]
        assert agent["error"].startswith("ClientError: An error occurred (AccessDenied")
        assert not [s for s in SECRETS if s in agent["error"]]
    job = _get(client, "/api/jobs/a-job").json()
    assert ARN in job["error"] and [e["level"] for e in job["events"]] == ["error", "debug"]
    assert not [s for s in SECRETS if s in json.dumps(job)]


@pytest.mark.parametrize("who", ["viewer", "biz", "ops"])
def test_whoever_may_not_deploy_reads_names_and_one_sentence(world, who):
    client = getattr(world, who)
    agent = _get(client, "/api/agents/a1").json()
    # a value that is not shown and no value are told apart
    assert agent["spec"]["env"] == {"API_TOKEN": HIDDEN, "REGION_HINT": HIDDEN, "EMPTY": ""}
    assert agent["details_hidden"] is True
    config = agent["spec"]["tools"][0]["config"]
    assert config["headers"] == {"X-Api-Key": HIDDEN}
    assert config["url"] == f"https://orders.example.test/v1?{HIDDEN}"
    assert agent["spec"]["mcp"]["stdio_wrapper"]["args"] == ["-y", "server", "--api-key", HIDDEN]
    assert agent["spec"]["system_prompt"] == "hi"  # everything else is as it was
    assert agent["error"] == agent["error_summary"] and NEEDED in agent["error"]
    job = _get(client, "/api/jobs/a-job").json()
    assert [e["level"] for e in job["events"]] == ["error"]  # no stack trace
    for text in (agent["error"], agent["deployments"][0]["stages"][0]["detail"], job["error"],
                 job["events"][0]["msg"]):
        assert NEEDED in text and "111122223333" not in text


def _every_get(client, ids):
    """(url, answer) of every ``GET`` route, its ids filled in from ``ids``."""
    skipped = re.compile(r"/stream|/events|/capabilities$|/system-update|{token}")
    http = TestClient(client.app, raise_server_exceptions=False, cookies=client.cookies,
                      headers=client.headers, client=("127.0.0.1", 4321))
    for path, operations in client.app.openapi()["paths"].items():
        if "get" not in operations or skipped.search(path):
            continue
        for n in range(2 if "{seq}" in path or "{agent_id}" in path else 1):
            url = re.sub(r"{(\w+)}", lambda m, n=n: (
                v := ids.get(m[1], ["x"]))[n % len(v)], path)
            for query in ("", "?from_seq=1&to_seq=2", f"?target_workspace_id="
                          f"{DEFAULT_WORKSPACE_ID}"):
                if query and not url.endswith(("/diff", "/resolution")):
                    continue
                yield url + query, http.get(url + query)


@pytest.fixture
def offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("this test makes no connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(aws_clients, "client", refuse)
    monkeypatch.setattr(aws_clients, "get_session", refuse)


@pytest.mark.parametrize(("who", "private"), [
    ("viewer", [*VALUES, SHAPED, "fakeawssecret6", "fake-env-token-1b", "n-value-7"]),
    ("ops", [*VALUES, SHAPED, "fakeawssecret6", "fake-env-token-1b", "n-value-7"]),
    ("dev", [SHAPED, "fakeawssecret6"]), ("admin", [SHAPED, "fakeawssecret6"]),
])
def test_no_get_route_answers_with_what_the_caller_may_not_read(world, offline, who, private):
    with SessionLocal() as db, project_context("shop"):
        user = db.query(User).filter(User.username == who).first()
        principal = f"user:{user.id}" if user else "config-admin"
        db.add(AssistantConversation(id="cv1", owner=who, owner_principal=principal, title="t",
                                     catalog={}, workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        db.add(AssistantProposal(
            id="pp1", workspace_id=DEFAULT_WORKSPACE_ID, conversation_id="cv1", revision=1,
            source="model", status="approved", content={"name": "x"}, content_hash="h",
            bindings={}, created_by=who, agent_id="a1", job_id="a-job"))
        db.commit()
    ids = {"agent_id": ["a1", "a2"], "job_id": ["a-job"], "seq": ["1", "2"],
           "bundle_id": ["a-bundle"], "promotion_id": ["a-promotion"], "canary_id": ["a-canary"],
           "exp_id": ["a-exp"], "conversation_id": ["cv1"], "run_id": ["a-run"],
           "project_id": ["shop"],
           "workspace_id": [DEFAULT_WORKSPACE_ID], "deployment_id": ["a-dep"]}
    leaks, answered = [], set()
    for url, response in _every_get(getattr(world, who), ids):
        if response.status_code == 200:
            answered.add(url)
        if found := [v for v in private if v in response.text]:
            leaks.append((url, found))
    assert leaks == []
    # the routes that show one: asked, and answered
    assert {
        "/api/agents", "/api/agents/a1", "/api/agents/a1/conversions",
        "/api/agents/a1/snapshots/1", "/api/agents/a1/snapshots/diff?from_seq=1&to_seq=2",
        "/api/jobs/a-job", "/api/promotions", "/api/promotions/a-promotion",
        "/api/promotions/a-promotion/plan", "/api/promotions/a-promotion/execution",
        "/api/release-bundles/a-bundle/export",
        f"/api/release-bundles/a-bundle/resolution?target_workspace_id={DEFAULT_WORKSPACE_ID}",
        "/api/runtime-canaries", "/api/runtime-canaries/a-canary", "/api/experiments",
        "/api/experiments/a-exp", "/api/assistant/architect/conversations/cv1",
        "/api/eval/runs", "/api/eval/runs/a-run", "/api/eval/scorecard",
    } <= answered


def test_another_projects_developer_reaches_nothing(world):
    for url in ("/api/agents/a1", "/api/jobs/a-job", "/api/agents/a1/snapshots/1",
                "/api/release-bundles/a-bundle/export", "/api/runtime-canaries/a-canary"):
        assert world.ola.get(url).status_code == 404, url


def test_a_department_administrator_has_no_data_of_its_projects(app, world):  # noqa: F811
    dana = _user("dana", grant=False)
    with SessionLocal() as db:
        from sqlalchemy import text

        department = db.execute(text("SELECT department_id FROM projects WHERE id='shop'")).scalar()
    assert world.admin.put(f"/api/departments/{department}/admins",
                           json={"add": [dana]}).status_code == 200
    client = _login(app, "dana")
    client.headers["X-Project"] = "shop"
    assert client.get("/api/agents/a1").status_code in (403, 404)
    # appointed and also a viewer of the project: the viewer's view, not more
    _member_of("shop", dana, "viewer")
    agent = _get(client, "/api/agents/a1").json()
    assert agent["spec"]["env"]["API_TOKEN"] == HIDDEN and agent["details_hidden"] is True


def test_in_an_isolated_workspace_the_right_to_deploy_decides(world):
    """Every agent a developer sees there — their own, one without a recorded creator, an
    administrator's — is one they may re-publish; another member's is not found."""
    ids = {}
    with SessionLocal() as db:
        ids = {u.username: u.id for u in db.query(User)}
        visibility.set_mode(db, db.get(Workspace, DEFAULT_WORKSPACE_ID), visibility.ISOLATED)
    _seed("shop", "b", created_by=ids["dev"])
    _seed("shop", "c", created_by=ids["owner"])
    assert _get(world.dev, "/api/agents/a1").json()["spec"]["env"] == ENV  # no creator
    assert _get(world.dev, "/api/agents/b1").json()["spec"]["env"] == ENV
    assert world.dev.get("/api/agents/c1").status_code == 404
    assert world.dev.get("/api/jobs/c-job").status_code == 404
    hidden = _get(world.viewer, "/api/agents/a1").json()
    assert hidden["spec"]["env"]["API_TOKEN"] == HIDDEN
    assert world.viewer.get("/api/agents/b1").status_code == 404
    assert _get(world.admin, "/api/agents/c1").json()["spec"]["env"] == ENV


def test_in_production_only_an_administrator_deploys_so_only_they_read_it(world):
    with SessionLocal() as db:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).tier = "prod"
        db.commit()
    agent = _get(world.dev, "/api/agents/a1").json()
    assert agent["spec"]["env"]["API_TOKEN"] == HIDDEN and "111122223333" not in agent["error"]
    assert _get(world.admin, "/api/agents/a1").json()["spec"]["env"] == ENV


def test_a_system_preset_is_an_administrators(world):
    from app.system_agents.presets import PRESETS

    key = next(iter(PRESETS)) if isinstance(PRESETS, dict) else PRESETS[0].key
    _seed("shop", "p", system_key=key, spec={"method": "harness"})
    agent = _get(world.dev, "/api/agents/p1").json()
    assert agent["spec"]["env"]["API_TOKEN"] == HIDDEN and agent["details_hidden"] is True
    shown = next(p for p in _get(world.dev, "/api/system-agents").json()["presets"]
                 if p["agent_id"] == "p1")
    assert NEEDED in shown["error"] and "111122223333" not in shown["error"]
    assert not [s for s in SECRETS if s in json.dumps(shown)]
    assert _get(world.admin, "/api/agents/p1").json()["spec"]["env"] == ENV
    shown = next(p for p in _get(world.admin, "/api/system-agents").json()["presets"]
                 if p["agent_id"] == "p1")
    assert ARN in shown["error"] and not [s for s in SECRETS if s in json.dumps(shown)]


def test_an_imported_runtime_has_nothing_to_hide(world):
    spec = {"protocol": "http", "discovery": {"runtime_name": "x", "aws_status": "READY"}}
    with SessionLocal() as db, project_context("shop"):
        db.add(Agent(id="d1", name="found", method="discovered", status="active", spec=spec,
                     workspace_id=DEFAULT_WORKSPACE_ID))
        db.commit()
    for client in (world.viewer, world.dev):
        agent = _get(client, "/api/agents/d1").json()
        assert agent["spec"] == spec and agent["error"] is None


def test_without_sign_in_everything_is_read(client):
    from tests.conftest import TEST_PROJECT

    _seed(TEST_PROJECT)
    agent = _get(client, "/api/agents/a1").json()
    assert agent["spec"]["env"] == ENV and ARN in agent["error"]
    assert agent["details_hidden"] is False


def test_taking_the_permission_away_takes_the_values_away(world):
    from app.services import access

    assert _get(world.dev, "/api/agents/a1").json()["spec"]["env"] == ENV
    with SessionLocal() as db:
        uid = db.query(User).filter(User.username == "dev").one().id
        db.get(ProjectMember, ("shop", uid)).overrides = {"agents.deploy": False}
        access.bump_epoch(db)
        db.commit()
    assert _get(world.dev, "/api/agents/a1").json()["spec"]["env"]["API_TOKEN"] == HIDDEN


# ── what changed between two versions ────────────────────────────────────────


def test_a_difference_names_the_variable_that_changed_and_not_its_value(world):
    url = "/api/agents/a1/snapshots/diff?from_seq=1&to_seq=2"
    rows = {r["field"]: r for r in _get(world.viewer, url).json()["changes"]}
    assert rows["env.API_TOKEN"] == {
        **rows["env.API_TOKEN"], "kind": "changed", "before": HIDDEN, "after": HIDDEN}
    assert (rows["env.NEW"]["before"], rows["env.NEW"]["after"]) == (None, HIDDEN)
    rows = {r["field"]: r for r in _get(world.dev, url).json()["changes"]}
    assert rows["env.API_TOKEN"]["after"] == "fake-env-token-1b"


# ── nothing is lost and no placeholder is stored ─────────────────────────────


@pytest.fixture
def editable(world, monkeypatch):
    """A zip agent a developer may re-publish, without AWS."""
    from app.services import skill_paths

    spec = {"name": "z-agent", "method": "zip_runtime", "system_prompt": "hi", "env": dict(ENV),
            "tools": [{"type": "rest", "name": "orders", "config": {
                "url": f"https://orders.example.test/v1?{QUERY}",
                "headers": {"X-Api-Key": HEADER}}}]}
    with SessionLocal() as db, project_context("shop"):
        db.add(Agent(id="z1", name="z-agent", method="zip_runtime", spec=spec, status="active",
                     resource_id="r-9", version="1", workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        snapshots.record_snapshot(db, db.get(Agent, "z1"))
        db.commit()
    monkeypatch.setattr(skill_paths, "check",
                        lambda db, ws, spec, **kw: SimpleNamespace(skills=[], prefixes=[]))
    monkeypatch.setattr(agents_router, "_validate_tool_auth", lambda *args: None)
    return world


def _settle(agent_id="z1"):
    with SessionLocal() as db, project_context(None):
        db.get(Agent, agent_id).status = "active"
        db.commit()


def test_what_a_developer_reads_can_be_sent_back(editable):
    spec = _get(editable.dev, "/api/agents/z1").json()["spec"]
    sent = editable.dev.post("/api/agents/z1/redeploy", json={**spec, "system_prompt": "new"})
    assert sent.status_code == 202, sent.text
    assert sent.json()["agent"]["spec"]["env"] == ENV  # the answer is the sender's view too
    stored = _stored("z1")
    assert stored["env"] == ENV and stored["system_prompt"] == "new"
    assert stored["tools"][0]["config"]["headers"] == {"X-Api-Key": HEADER}


def test_what_somebody_else_reads_is_refused_when_it_is_sent(editable):
    """A page opened before the permission was granted, or a spec handed on by a viewer."""
    shown = _get(editable.viewer, "/api/agents/z1").json()["spec"]
    assert editable.viewer.post("/api/agents/z1/redeploy", json=shown).status_code == 403
    refused = editable.dev.post("/api/agents/z1/redeploy", json=shown)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "agent.hidden_values"
    assert set(refused.json()["detail"]["fields"]) == {
        "env.API_TOKEN", "env.REGION_HINT", "tools.config.url", "tools.config.headers.X-Api-Key"}
    assert editable.dev.post("/api/agents", json={**shown, "name": "a-copy"}).json()[
        "code"] == "agent.hidden_values"
    assert _stored("z1")["env"] == ENV and editable.launched == []


def test_a_viewer_reading_in_between_changes_nothing(editable):
    _get(editable.viewer, "/api/agents/z1")
    _get(editable.viewer, "/api/agents")
    spec = _get(editable.dev, "/api/agents/z1").json()["spec"]
    _get(editable.viewer, "/api/agents/z1/snapshots/1")
    assert editable.dev.post("/api/agents/z1/redeploy", json=spec).status_code == 202
    _get(editable.viewer, "/api/agents/z1")
    assert _stored("z1")["env"] == ENV
    with SessionLocal() as db, project_context(None):
        kept = [s.spec["env"] for s in db.query(SpecSnapshot).filter(SpecSnapshot.agent_id == "z1")]
    assert kept == [ENV, ENV]


def test_a_rollback_and_an_inbound_auth_switch_keep_the_values(editable):
    with SessionLocal() as db, project_context(None):
        agent = db.get(Agent, "z1")
        agent.spec = {**agent.spec, "env": {"API_TOKEN": "later"}}
        db.commit()
    rolled = editable.dev.post("/api/agents/z1/snapshots/1/rollback")
    assert rolled.status_code == 202, rolled.text
    assert _stored("z1")["env"] == ENV
    _settle()
    switched = editable.dev.post("/api/agents/z1/inbound-auth", json={"inbound_auth": None})
    assert switched.status_code == 202, switched.text
    assert _stored("z1")["env"] == ENV


def test_a_release_carries_the_values_whoever_freezes_it(editable):
    """release_ops may not read them, and the bundle they make is complete."""
    made = editable.ops.post("/api/agents/z1/release-bundles", json={})
    assert made.status_code == 201, made.text
    with SessionLocal() as db, project_context(None):
        assert db.get(ReleaseBundle, made.json()["id"]).spec["env"] == ENV
    url = f"/api/release-bundles/{made.json()['id']}/export"
    theirs, full = _get(editable.ops, url), _get(editable.dev, url)
    assert ENV["API_TOKEN"] in full.text and ENV["API_TOKEN"] not in theirs.text
    assert theirs.headers["X-Bundle-Digest"] == full.headers["X-Bundle-Digest"]


def test_somebody_who_may_only_convert_makes_a_complete_twin(editable, monkeypatch):
    import app.services.harness_convert as hc
    from app.services import access
    from tests.test_harness_convert import MAIN_PY, PYPROJECT

    with SessionLocal() as db, project_context("shop"):
        db.add(Agent(id="h1", name="h-agent", method="harness", status="active",
                     spec={"name": "h-agent", "method": "harness", "system_prompt": "sp",
                           "env": dict(ENV)}, resource_id="r-h", workspace_id=DEFAULT_WORKSPACE_ID,
                     arn="arn:aws:bedrock-agentcore:us-west-2:111122223333:harness/h"))
        uid = db.query(User).filter(User.username == "dev").one().id
        db.get(ProjectMember, ("shop", uid)).overrides = {"agents.deploy": False}
        access.bump_epoch(db)
        db.commit()
    wired = {"MEMORY_X_ID": "fake-memory-id-8"}
    monkeypatch.setattr(hc, "export_harness",
                        lambda arn: {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT})
    monkeypatch.setattr(hc, "discover_env", lambda *args: dict(wired))
    made = editable.dev.post("/api/agents/h1/convert")
    assert made.status_code == 202, made.text
    assert made.json()["agent"]["spec"]["env"] == {"MEMORY_X_ID": HIDDEN}
    assert _stored(made.json()["agent"]["id"])["env"] == wired


# ── code and output that repeat a value ──────────────────────────────────────


def test_generated_code_and_runtime_output_repeat_no_value(world, monkeypatch):
    from app.services import agent_source, runtime_logs

    printed = f"ready {ENV['API_TOKEN']} {ENV['REGION_HINT']} {HEADER} done"
    monkeypatch.setattr(runtime_logs, "log_group_of", lambda agent, logs: "/g")
    monkeypatch.setattr(runtime_logs.log_streams, "recent_sessions", lambda *args: [])
    monkeypatch.setattr(runtime_logs.log_streams, "runtime_events", lambda *args, **kw: {
        "events": [{"message": printed, "timestamp": 1}], "session_match": None,
        "hidden_unattributed": 0, "next_token": None})
    monkeypatch.setattr(aws_clients, "client", lambda *args, **kw: object())
    url = "/api/agents/a1/runtime-logs"
    assert _get(world.dev, url).json()["events"][0]["message"] == printed
    shown = _get(world.viewer, url).json()["events"][0]["message"]
    assert shown.startswith("ready") and not [v for v in VALUES if v in shown]

    servers = json.dumps({"docs": {"url": f"https://h.example.test/?{QUERY}",
                                   "headers": {"Authorization": f"Bearer {HEADER}"},
                                   "env": {"T": ENV["API_TOKEN"]}}})
    _seed("shop", "k", spec={"method": "container", "env": {"LAUNCHPAD_MCP_SERVERS": servers}})
    code = f"import os\nMCP_SERVERS = {json.loads(servers)!r}\n"
    import io
    import zipfile

    def package(*args, **kwargs):
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as z:
            z.writestr("main.py", code)
        return zipfile.ZipFile(raw), None

    monkeypatch.setattr(agent_source, "_open_zip", package)
    monkeypatch.setattr(agent_source, "_artifacts_bucket", lambda ws: "b")
    url = "/api/agents/k1/source"
    assert _get(world.dev, url).json()["files"][0]["content"] == code
    shown = _get(world.viewer, url).json()["files"][0]["content"]
    assert shown.startswith("import os\nMCP_SERVERS = {'docs'")
    assert not [v for v in VALUES if v in shown]


def test_what_aws_says_of_an_endpoint_and_a_gateway_target(world, monkeypatch):
    from app.services import mcp_servers

    monkeypatch.setattr(agents_router, "control_client", lambda ctx: None)
    monkeypatch.setattr(agents_router, "list_agent_versions", lambda control, agent: {
        "versions": [], "endpoints": [{"name": "DEFAULT", "failure_reason": ERROR},
                                      {"name": "live", "failure_reason": None}]})
    monkeypatch.setattr(mcp_servers, "server_status", lambda ws, agent: {
        "status_reasons": [ERROR], "tools_error": None, "operation": {
            "status": "failed", "error": ERROR}})
    _seed("shop", "m", spec={"protocol": "mcp"})
    for who, whole in (("dev", True), ("viewer", False)):
        endpoints = _get(getattr(world, who), "/api/agents/m1/versions").json()["endpoints"]
        status = _get(getattr(world, who), "/api/agents/m1/mcp").json()
        assert endpoints[1]["failure_reason"] is None
        for text in (endpoints[0]["failure_reason"], status["status_reasons"][0],
                     status["operation"]["error"]):
            assert NEEDED in text and (ARN in text) is whole
            assert not [s for s in SECRETS if s in text]


def test_a_canarys_step_is_still_told_from_its_error(world):
    """The console offers the step that failed again, and reads it from "<step>: "."""
    with SessionLocal() as db, project_context("shop"):
        db.get(RuntimeCanary, "a-canary").error = f"advance: {ERROR}"
        db.get(Experiment, "a-exp").error = f"promote: {ERROR}"
        db.commit()
    for client in (world.dev, world.viewer):
        for url, step in (("/api/runtime-canaries/a-canary", "advance: "),
                          ("/api/experiments/a-exp", "promote: ")):
            error = _get(client, url).json()["error"]
            assert error.startswith(step) and NEEDED in error
            assert not [s for s in SECRETS if s in error]
