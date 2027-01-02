"""Who reads the values set in an agent's spec and the whole of a failed deploy
(``services/spec_view``), asked over HTTP by signed-in people of every role.

One agent holds a different value everywhere a credential can be written, and its failed
deploy quotes some of them. Whoever may not deploy it reads none of them from any ``GET``
route; whoever may reads them, and can send back what they read without losing one."""

import json
import re
import socket
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

import app.routers.agents as agents_router
from app.assistant import purge as assistant_purge
from app.core import spec_values
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.evaluation.models import EvalRun
from app.models.assistant import AssistantConversation, AssistantMessage, AssistantProposal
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
from app.services import (
    aws_clients,
    project_isolation,
    project_migration,
    promotion_exec,
    snapshots,
    visibility,
)
from tests.test_project_scope import _login, _member_of, _project, _user, app  # noqa: F401
from tests.test_projects_api import _admin

HIDDEN = spec_values.HIDDEN
ENV = {"API_TOKEN": "fake-env-token-1", "REGION_HINT": "fake-plain-value-2", "EMPTY": ""}
HEADER, QUERY, ARG = "fake-header-value-3", "key=fake-query-value-4", "fake-arg-value-5"
POSITIONAL = "postgresql://u:fake-dsn-value-9@db.example.test/x"  # no flag says it is a secret
OLD = {"API_TOKEN": "fake-env-token-1b", "NEW": "fake-old-value-7"}  # of a later version
SHAPED = "sk-fakeshaped1234567890"  # in an error only: known by its shape
AWS = "aws_secret_access_key=fakeawssecret6"
VALUES = [ENV["API_TOKEN"], ENV["REGION_HINT"], HEADER, "fake-query-value-4", ARG,
          "fake-dsn-value-9", *OLD.values()]
SECRETS = [ENV["API_TOKEN"], HEADER, SHAPED, "fakeawssecret6"]
ARN = "arn:aws:iam::111122223333:role/deployer"
# All of it in the first sentence: the second one is not in a short reason anyway.
ERROR = (f"ClientError: An error occurred (AccessDeniedException) when calling the "
         f"CreateAgentRuntime operation: {ARN} is not authorized to perform: iam:PassRole "
         f"{ENV['API_TOKEN']} {ENV['REGION_HINT']} {HEADER} fake-query-value-4 {ARG} {SHAPED} "
         f"{AWS}")
# and where the cut at 140 characters cannot be what hides them
SHORT = [f"RuntimeError: cannot start {value} here"
         for value in (ENV["API_TOKEN"], ENV["REGION_HINT"], HEADER, "fake-query-value-4", ARG,
                       POSITIONAL, SHAPED, AWS)]
OLD_ERROR = f"RuntimeError: cannot start {OLD['API_TOKEN']} {OLD['NEW']} here"
# the sentence an operator needs; both forms keep it
JOBS = ("release", "migration", "provisioning", "purge", "pinned")
NEEDED = "is not authorized to perform: iam:PassRole"


def _spec(name="team-agent", method="byoc", **fields):
    return {
        "name": name, "method": method, "model_id": "m", "system_prompt": "hi",
        "env": dict(ENV),
        "tools": [{"type": "rest", "name": "orders", "config": {
            "url": f"https://orders.example.test/v1?{QUERY}", "method": "GET",
            "headers": {"X-Api-Key": HEADER}}}],
        "mcp": {"target_name": "t", "stdio_wrapper": {
            "command": "npx", "args": ["-y", POSITIONAL, "--api-key", ARG]}},
        # the Harness export writes a tool's address into the code
        "code_bundle": {"mcp_client/client.py": f"url = 'https://orders.example.test/v1?{QUERY}'"},
        **fields,
    }


def _seed(pid: str, prefix: str = "a", *, created_by=None, system_key=None, **agent_fields):
    """The agent with everything that repeats its spec or its failure."""
    stage = [{"name": "deploy", "status": "failed", "detail": ERROR}]
    log = "\n".join(json.dumps({"stage": "deploy", "level": level, "msg": msg, "ts": "t"})
                    for level, msg in (("error", ERROR), ("debug", ERROR),
                                       *(("info", text) for text in SHORT)))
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
        agent.spec = {**spec, "env": {**ENV, **OLD}}
        db.flush()
        snapshots.record_snapshot(db, agent)
        agent.spec = spec
        db.add(Job(id=f"{prefix}-job", type="deploy", status="failed", error=ERROR, log=log,
                   payload={"agent_id": a}, workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        db.add(Deployment(id=f"{prefix}-dep", agent_id=a, job_id=f"{prefix}-job", status="failed",
                          stages=stage, workspace_id=DEFAULT_WORKSPACE_ID))
        # of the version before: what it quotes is not in today's spec
        db.add(Deployment(id=f"{prefix}-dep0", agent_id=a, status="failed",
                          started_at=datetime(2026, 1, 1, tzinfo=UTC),
                          stages=[{"name": "deploy", "status": "failed", "detail": OLD_ERROR}],
                          workspace_id=DEFAULT_WORKSPACE_ID))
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
                         job_id=f"{prefix}-release", workspace_id=DEFAULT_WORKSPACE_ID))
        # jobs as their own code writes them: none of these names an agent at the top
        nested = [{"agent_id": a, "name": spec["name"], "status": "failed", "error": text,
                   "detail": text, "steps": {"republish": {"status": "failed", "detail": text}}}
                  for text in (ERROR, OLD_ERROR, *SHORT)]
        steps = [{"name": "redeploy", "status": "failed", "detail": text} for text in SHORT]
        scope = {"project_id": pid, "workspace_id": DEFAULT_WORKSPACE_ID}
        for name, kind, payload in (
            ("release", promotion_exec.JOB_TYPE,
             {"promotion_id": f"{prefix}-promotion", "bundle_id": f"{prefix}-bundle",
              "action": "execute"}),
            ("migration", project_migration.JOB_TYPE,
             {**scope, "direction": "isolate", "stages": steps, "agents": nested}),
            ("provisioning", project_isolation.JOB_TYPE, {**scope, "stages": steps}),
            ("purge", assistant_purge.JOB_TYPE,
             {"conversation_id": "cv1", "step": {"key": "agent", "state": "failed",
                                                 "detail": SHORT[0]},
              "progress": {"agent": {"state": "failed", "detail": SHORT[1]}},
              "blocker": {"code": "x", "message": SHORT[2], "detail": {"reason": SHORT[3]}},
              "owned": {"agents": [{"id": a, "spec": spec}]}}),
            ("pinned", "deploy_agent",
             {"agent_id": a, "assistant": {"tools": spec["tools"]}, "later": {"field": ERROR}}),
        ):
            db.add(Job(id=f"{prefix}-{name}", type=kind, status="failed", error=SHORT[0], log=log,
                       payload=payload, workspace_id=DEFAULT_WORKSPACE_ID, project_id=pid))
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
    assert ARN in job["error"] and [e["level"] for e in job["events"]][:2] == ["error", "debug"]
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
    assert agent["spec"]["mcp"]["stdio_wrapper"]["args"] == ["-y", HIDDEN, "--api-key", HIDDEN]
    assert agent["spec"]["code_bundle"] == {"mcp_client/client.py": HIDDEN}
    assert agent["spec"]["system_prompt"] == "hi"  # everything else is as it was
    assert agent["error"] == agent["error_summary"] and NEEDED in agent["error"]
    job = _get(client, "/api/jobs/a-job").json()
    assert {e["level"] for e in job["events"]} == {"error", "info"}  # no stack trace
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
        for n in range(max((len(ids[name]) for name in re.findall(r"{(\w+)}", path)
                            if name in ids), default=1)):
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
    ("viewer", [*VALUES, SHAPED, "fakeawssecret6"]),
    ("ops", [*VALUES, SHAPED, "fakeawssecret6"]),
    ("dev", [SHAPED, "fakeawssecret6"]), ("admin", [SHAPED, "fakeawssecret6"]),
])
def test_no_get_route_answers_with_what_the_caller_may_not_read(world, offline, who, private):
    with SessionLocal() as db, project_context("shop"):
        user = db.query(User).filter(User.username == who).first()
        principal = f"user:{user.id}" if user else "config-admin"
        db.add(AssistantConversation(id="cv1", owner=who, owner_principal=principal, title="t",
                                     catalog={}, workspace_id=DEFAULT_WORKSPACE_ID,
                                     purge_job_id="a-purge"))
        db.flush()
        db.add(AssistantMessage(workspace_id=DEFAULT_WORKSPACE_ID, conversation_id="cv1", turn=1,
                                role="error", text=f"E: {SHAPED} {AWS}"))
        db.add(AssistantProposal(
            id="pp1", workspace_id=DEFAULT_WORKSPACE_ID, conversation_id="cv1", revision=1,
            source="model", status="approved", content={"name": "x"}, content_hash="h",
            bindings={}, created_by=who, agent_id="a1", job_id="a-job"))
        db.commit()
    ids = {"agent_id": ["a1", "a2"], "seq": ["1", "2"],
           "job_id": ["a-job", *(f"a-{name}" for name in JOBS)],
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
        "/api/jobs/a-job", *(f"/api/jobs/a-{name}" for name in JOBS), "/api/promotions",
        "/api/projects/shop/isolation", "/api/projects/shop/isolation/migration",
        "/api/agents/a1/release", "/api/promotions/a-promotion",
        "/api/promotions/a-promotion/plan", "/api/promotions/a-promotion/execution",
        "/api/release-bundles/a-bundle/export",
        f"/api/release-bundles/a-bundle/resolution?target_workspace_id={DEFAULT_WORKSPACE_ID}",
        "/api/runtime-canaries", "/api/runtime-canaries/a-canary", "/api/experiments",
        "/api/experiments/a-exp", "/api/assistant/architect/conversations/cv1",
        "/api/assistant/architect/conversations/cv1/footprint",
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
    assert rows["env.API_TOKEN"]["after"] == OLD["API_TOKEN"]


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
        "env.API_TOKEN", "env.REGION_HINT", "tools.orders.config.url",
        "tools.orders.config.headers.X-Api-Key"}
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


# ── turns: what a stream says of a failure ───────────────────────────────────


def _frames(response):
    assert response.status_code == 200, response.text
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]


@pytest.mark.parametrize("who", ["biz", "dev"])
def test_a_chat_turn_that_fails_repeats_no_credential(editable, monkeypatch, who):
    """A chat may be anybody's: the stream, resuming it, the thread and the sync call."""
    from app.services import chat as chat_service
    from app.services import chat_turns

    with SessionLocal() as db, project_context(None):
        db.get(Agent, "z1").arn = "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/z"
        db.commit()

    def fails(*args, **kwargs):
        raise RuntimeError(ERROR)
        yield

    monkeypatch.setattr(chat_service, "invoke_agent_events", fails)
    client = getattr(editable, who)
    session = "s" * 40
    texts = [client.post("/api/chat/z1", json={"prompt": "hi", "session_id": session})]
    assert any("is not authorized" in str(frame.get("message")) for frame in _frames(texts[0]))
    turn = next(iter(chat_turns.registry._turns.values()))
    texts.append(client.get(f"/api/chat/z1/turns/{turn.id}/events?after=0"))
    texts.append(client.get(f"/api/chat/z1/history?session_id={session}"))
    assert [m["role"] for m in texts[2].json()["messages"]] == ["user", "error"]

    def refused(*args, **kwargs):
        raise ClientError({"Error": {"Code": "ServiceUnavailableException", "Message": ERROR}},
                          "InvokeAgentRuntime")

    monkeypatch.setattr(agents_router, "invoke_agent_text", refused)
    texts.append(client.post("/api/agents/z1/invoke", json={"prompt": "hi"}))
    assert texts[3].status_code == 502 and "upstream_message" in texts[3].json()["detail"]
    set_here = [ENV["API_TOKEN"], ENV["REGION_HINT"], HEADER, "fake-query-value-4"]
    private = SECRETS if who == "dev" else [*set_here, *SECRETS]
    for response in texts:
        assert not [v for v in private if v in response.text], response.text


def test_an_assistant_turn_that_fails_repeats_no_credential(world, monkeypatch):
    from app.assistant import service

    monkeypatch.setattr(service, "data_client", lambda workspace: None)
    source = service.run_turn

    def fails(db, conversation, *args, **kwargs):
        # the failure inside a turn: raised where the Harness is invoked
        monkeypatch.setattr(service.hc, "invoke_harness_events", _raises)
        yield from source(db, conversation, *args, **kwargs)

    def _raises(*args, **kwargs):
        raise RuntimeError(f"cannot start {SHAPED} {AWS}")
        yield

    monkeypatch.setattr(service, "run_turn", fails)
    _architect(world)
    shown = world.biz.post("/api/assistant/architect/conversations/cv9/turns", json={"prompt": "x"})
    assert any("cannot start" in str(frame.get("message")) for frame in _frames(shown)), shown.text
    thread = world.biz.get("/api/assistant/architect/conversations/cv9")
    assert "cannot start" in thread.text
    for response in (shown, thread):
        assert not [v for v in (SHAPED, "fakeawssecret6") if v in response.text]


def _denied(hidden: str, limit: int, before: str = "") -> ClientError:
    """An AWS error that quotes ``hidden`` across the place where its text is cut."""
    said = f"{before}{ARN} {NEEDED} "
    framed = len(str(ClientError({"Error": {"Code": "AccessDeniedException", "Message": said}},
                                 "ListRegistryRecords")))
    pad = "x " * ((limit - framed - len(hidden) // 2) // 2)
    return ClientError({"Error": {"Code": "AccessDeniedException",
                                  "Message": f"{said}{pad}{hidden} on it"}}, "ListRegistryRecords")


def _fails(exc):
    def call(*args, **kwargs):
        raise exc
    return call


@pytest.fixture
def unreadable(world, monkeypatch):
    """The architect's conversation, shared with its project, in a workspace whose resources
    cannot be read: every source fails with an error that quotes a key."""
    from app.assistant import service, tool_catalog
    from app.services import knowledge, registry_console

    _architect(world)
    with SessionLocal() as db:
        db.get(AssistantConversation, "cv9").shared = True
        db.get(Workspace, DEFAULT_WORKSPACE_ID).resources = {"kb_gateway_id": "gw-kb"}
        db.commit()
    error = _denied(SHAPED, 200)
    monkeypatch.setattr(registry_console, "attachable_records", lambda ws: {
        "mcp_servers": [
            {"gateway": True, "name": "hr", "record_id": "rec-1", "gateway_id": "g-1"},
            {"name": "docs-7", "url": "https://docs.example.test/mcp"}],
        "skills": [{"name": "team-notes-2", "path": "s3://b/skills/team-notes-2/"}]})
    monkeypatch.setattr(registry_console, "resolve_gateway_attachments", _fails(error))
    monkeypatch.setattr(tool_catalog, "remote_tool_names", _fails(ValueError(str(error))))
    monkeypatch.setattr(service, "skill_content_snapshot", _fails(error))
    monkeypatch.setattr(knowledge, "list_kbs", _fails(error))
    monkeypatch.setattr(service, "control_client", _fails(error))
    return world


ARCHITECT = "/api/assistant/architect/conversations/cv9"


def test_why_the_assistant_could_not_read_a_resource(unreadable):
    """Whole for who may deploy, one sentence for the rest, and a credential for nobody, also
    where the text is cut."""
    for who, whole in (("biz", False), ("dev", True)):
        person = getattr(unreadable, who)
        refreshed = person.post(f"{ARCHITECT}/catalog")
        assert refreshed.status_code == 200, refreshed.text
        body = refreshed.json()
        for warnings in (body["catalog"]["warnings"], body["conversation"]["catalog"]["warnings"],
                         _get(person, ARCHITECT).json()["catalog"]["warnings"]):
            told = {text.split(" un")[0]: text for text in warnings}
            assert set(told) == {
                "gateway resolution", "runtime tools for mcp:docs-7",
                "skill 'team-notes-2' content", "knowledge base catalog",
                "knowledge-base gateway", "third-party evaluator listing"}
            for what, text in told.items():
                assert "sk-" not in text, text
                assert ("refresh the catalog" in text) is what.startswith("runtime tools"), text
                assert NEEDED in text and (ARN in text) is whole, text


def test_a_resource_warning_stored_before_is_shown_by_the_same_rule(unreadable):
    old = f"registry catalog unavailable: ClientError: {ARN} {NEEDED} {SHAPED} {AWS}"
    unknown = f"a later source is broken: {ARN} {SHAPED}"
    with SessionLocal() as db:
        db.get(AssistantConversation, "cv9").catalog = {"warnings": [old, unknown]}
        db.commit()
    for who, whole in (("biz", False), ("dev", True)):
        shown = _get(getattr(unreadable, who), ARCHITECT).json()["catalog"]["warnings"]
        assert shown[0].startswith("registry catalog unavailable: ") and NEEDED in shown[0]
        for text in shown:
            assert (ARN in text) is whole
            assert not [v for v in (SHAPED, "fakeawssecret6") if v in text]


def test_the_assistants_model_reads_one_sentence_of_a_resource_warning(unreadable):
    """It repeats what it reads to whoever asks."""
    from app.assistant import service

    assert unreadable.dev.post(f"{ARCHITECT}/catalog").status_code == 200
    with SessionLocal() as db, project_context("shop"):
        prompt = service._preamble(db.get(AssistantConversation, "cv9"))
    assert "knowledge base catalog unavailable: " in prompt and NEEDED in prompt
    assert ARN not in prompt and "sk-" not in prompt


def _architect(world):
    from app.system_agents.presets import get_preset

    preset = get_preset("aws-agent-solution-architect")
    with SessionLocal() as db, project_context("shop"):
        uid = db.query(User).filter(User.username == "biz").one().id
        row = db.get(Workspace, DEFAULT_WORKSPACE_ID)
        row.bootstrap_status = "ready"
        db.add(Agent(id="arch", name=preset.name, method="harness", status="active",
                     system_key=preset.key, resource_id="h", arn="arn:aws:x:us-west-2:1:harness/h",
                     spec={"name": preset.name, "method": "harness"}, project_id=None,
                     workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        db.get(Agent, "arch").project_id = None
        db.add(AssistantConversation(id="cv9", owner="biz", owner_principal=f"user:{uid}",
                                     title="t", catalog={}, preset_agent_id="arch",
                                     workspace_id=DEFAULT_WORKSPACE_ID))
        db.commit()


def test_the_coding_stream_repeats_no_credential(world, monkeypatch):
    from app.coding import runtime_client, stream
    from app.coding.models import CodingRepo, CodingTurn

    with SessionLocal() as db, project_context("shop"):
        uid = db.query(User).filter(User.username == "biz").one().id
        db.add(CodingRepo(id="r1", name="repo", workspace_id=DEFAULT_WORKSPACE_ID, created_by=uid,
                          created_by_name="biz", owner_principal=f"user:{uid}", session_id="c" * 40,
                          status="idle"))
        db.flush()
        db.add(CodingTurn(id="t1", repo_id="r1", turn_id="t1", status="failed", prompt="x",
                          error=f"failed {SHAPED} {AWS}", workspace_id=DEFAULT_WORKSPACE_ID))
        db.commit()

    def fails(*args, **kwargs):
        raise RuntimeError(f"cannot read {SHAPED} {AWS}")

    monkeypatch.setattr(runtime_client, "repo_call", fails)
    monkeypatch.setattr(runtime_client, "require_runtime_arn", lambda ctx: "arn")
    monkeypatch.setattr(stream, "MAX_STREAM_SECONDS", 5)
    shown = world.biz.get("/api/coding/repos/r1/events")
    assert "cannot read" in shown.text
    detail = world.biz.get("/api/coding/repos/r1")
    assert "failed [redacted]" in detail.text
    for response in (shown, detail):
        assert not [v for v in (SHAPED, "fakeawssecret6") if v in response.text]


# ── moving a gated agent's live endpoint ─────────────────────────────────────


def test_why_the_live_endpoint_did_not_move(world):
    """Whole for who may sign the release, without the values; one sentence for the rest."""
    from app.dlc import releases

    with pytest.raises(RuntimeError):
        with releases.moving("a1", "rollback"):
            releases._started("a1", "2")
            raise RuntimeError(ERROR)
    try:
        said = {who: _get(getattr(world, who), "/api/agents/a1/release").json()
                for who in ("viewer", "biz", "ops", "dev", "admin")}
    finally:
        releases._MOVES.clear()
    for who, payload in said.items():
        text = payload["operation"]["error"]["message"]
        assert NEEDED in text and not [v for v in SECRETS if v in text]
        assert (ARN in text) is (who in ("ops", "dev", "admin")), who
        assert payload["details_hidden"] is (who in ("viewer", "biz"))
        if who in ("viewer", "biz", "ops"):
            assert not [v for v in VALUES if v in text]
    # in production only an administrator signs, so operations reads what the others do
    with SessionLocal() as db:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).tier = "prod"
        db.commit()
    assert _get(world.ops, "/api/agents/a1/release").json()["details_hidden"] is True


@pytest.mark.parametrize("hidden", [SHAPED, ENV["API_TOKEN"], ENV["REGION_HINT"]])
def test_an_endpoint_error_is_hidden_before_it_is_cut(world, monkeypatch, hidden):
    import app.routers.dlc as dlc_router
    from app.dlc import releases

    monkeypatch.setattr(dlc_router, "control_client", lambda ctx: object())
    monkeypatch.setattr(releases, "endpoint_version", _fails(_denied(hidden, 200)))
    with SessionLocal() as db:
        db.get(Agent, "a1").endpoint_mode = "live"
        db.commit()
    with pytest.raises(ClientError), releases.moving("a1", "rollback"):
        releases._started("a1", "2")
        raise _denied(hidden, 500)
    part = hidden[:6]
    try:
        for who in ("viewer", "ops") + (("dev",) if hidden != ENV["REGION_HINT"] else ()):
            said = _get(getattr(world, who), "/api/agents/a1/release").json()
            state, moved = said["state"]["error"], said["operation"]["error"]["message"]
            assert len(state) <= 200 and len(moved) <= 500
            for text in (state, moved):
                assert NEEDED in text and (ARN in text) is (who != "viewer")
                assert part not in text, text
    finally:
        releases._MOVES.clear()


# ── why an evaluation or a demo turn failed ──────────────────────────────────


def test_why_a_session_was_not_evaluated(world):
    """Rows as they were written before anything was masked: a viewer and a member without the
    right to deploy read one sentence, who may deploy reads the rest, and nobody a credential."""
    failed = f"ClientError: {ARN} {NEEDED} {ENV['API_TOKEN']} {SHAPED} {AWS}"
    with SessionLocal() as db:
        run = db.get(EvalRun, "a-run")
        run.scenario_failures = [{"scenario_id": "s1", "code": "ClientError", "retries": "2",
                                  "error": failed}]
        run.session_failures = {"total": 2, "failed": 1, "kind": "evaluator_error", "sessions": [
            {"session_id": "x", "index": 1, "kind": "evaluator_error", "error_type": "E",
             "message": failed}]}
        db.commit()
    for who, whole in (("viewer", False), ("biz", False), ("ops", False), ("dev", True),
                       ("admin", True)):
        person = getattr(world, who)
        for run in (_get(person, "/api/eval/runs/a-run").json(),
                    _get(person, "/api/eval/runs").json()["runs"][0]):
            [scenario], [session] = run["scenario_failures"], run["session_failures"]["sessions"]
            assert (scenario["scenario_id"], scenario["retries"]) == ("s1", "2")
            assert (session["session_id"], session["kind"]) == ("x", "evaluator_error")
            for text in (scenario["error"], session["message"]):
                assert NEEDED in text and (ARN in text) is whole, (who, text)
                assert not [v for v in SECRETS if v in text], (who, text)


def _whole_run_fails(monkeypatch, said):
    """``a-run`` as the real replay leaves it when its agent fails every scenario."""
    from app.evaluation import service, simulation
    from tests.conftest import ws_ctx

    monkeypatch.setattr(service, "data_client", lambda ws: None)
    monkeypatch.setattr(simulation, "is_simulated", lambda scenario: True)
    monkeypatch.setattr(simulation, "run_simulated_scenario", _fails(RuntimeError(said)))
    service.execute_run(
        "a-run", workspace=ws_ctx(), agent_arn="arn:x", method="harness", service_name="s",
        log_group="/g", evaluators=["Builtin.Correctness"], mode="evaluators", wait_seconds=0,
        items=[{"scenario_id": n, "turns": [{"input": n}]} for n in ("p1", "p2")])


READERS = (("viewer", False), ("biz", False), ("ops", False), ("dev", True), ("admin", True))


def test_a_run_whose_every_scenario_failed(world, monkeypatch):
    """Its error is the first scenario's, word for word: also the value of a variable that no
    pattern knows, which only the agent's settings tell."""
    _whole_run_fails(monkeypatch, f"{ARN} {NEEDED} with {ENV['API_TOKEN']} in "
                                  f"{ENV['REGION_HINT']} {SHAPED}")
    with SessionLocal() as db:
        assert ENV["API_TOKEN"] in db.get(EvalRun, "a-run").error  # it is hidden when it is read
    for who, whole in READERS:
        person = getattr(world, who)
        card = [r for r in _get(person, "/api/eval/scorecard").json()["runs"]
                if r["id"] == "a-run"]
        runs = [_get(person, "/api/eval/runs/a-run").json(),
                _get(person, "/api/eval/runs").json()["runs"][0], *card,
                *_get(person, "/api/eval/runs/compare-pair?a=a-run&b=a-run").json()[
                    "runs"].values()]
        assert len(runs) == 5
        for run in runs:
            text = run["error"]
            assert text.startswith("RuntimeError: all 2 " if whole else "all 2 "), (who, text)
            assert NEEDED in text and (ARN in text) is whole, (who, text)
            assert not [v for v in (ENV["API_TOKEN"], SHAPED) if v in text], (who, text)
            assert (ENV["REGION_HINT"] in text) is whole, (who, text)


def test_a_short_run_error_still_says_how_many_sessions_failed(world):
    """The console reads from it how much of an older run was scored."""
    counted = "3 of 10 sessions failed during batch evaluation."
    stored = {
        counted: counted.rstrip("."),
        f"{ARN} {NEEDED}. {counted}": None,
        f"{{'code': 'x', 'message': '{counted}'}}": None,
    }
    for error, exact in stored.items():
        with SessionLocal() as db:
            run = db.get(EvalRun, "a-run")
            run.status, run.error = "completed", error
            db.commit()
        text = _get(world.viewer, "/api/eval/runs/a-run").json()["error"]
        assert "3 of 10 sessions failed" in text and "111122223333" not in text, text
        assert exact is None or text == exact
        assert _get(world.dev, "/api/eval/runs/a-run").json()["error"] == error


def test_a_judges_own_error_follows_the_same_rule(world, monkeypatch):
    from app.evaluation import service

    said = f"{ARN} {NEEDED} {ENV['API_TOKEN']} {SHAPED}"
    monkeypatch.setattr(service, "run_results", lambda run, *, workspace: {
        "available": True, "sessions": [{"session_id": "s1", "results": [
            {"evaluator_id": "e", "error_type": "E", "error_message": said},
            {"evaluator_id": "f", "score": 1.0, "error_message": None}]}]})
    with SessionLocal() as db:
        run = db.get(EvalRun, "a-run")
        run.session_ids, run.dataset_id = ["s1"], "d1"
        run.scenario_map = {"s1": {"scenario_id": "p1", "input": "x"}}
        db.commit()
    for who, whole in READERS:
        person = getattr(world, who)
        compared = _get(person, "/api/eval/runs/compare-pair?a=a-run&b=a-run").json()
        for records in (_get(person, "/api/eval/runs/a-run/results").json()["sessions"][0][
                            "results"], compared["cases"][0]["a"]["results"]):
            failed, scored = records
            assert scored == {"evaluator_id": "f", "score": 1.0, "error_message": None}
            text = failed["error_message"]
            assert NEEDED in text and (ARN in text) is whole, (who, text)
            assert not [v for v in (ENV["API_TOKEN"], SHAPED) if v in text], (who, text)


def test_why_a_continuous_report_failed(world, monkeypatch):
    from app.evaluation import online

    said = f"{ARN} {NEEDED} {ENV['API_TOKEN']} {SHAPED}"
    arn = "arn:aws:bedrock-agentcore:us-west-2:1:online-evaluation-config/oe-1"
    monkeypatch.setattr(online, "get_config", lambda *a, **kw: {
        "arn": arn, "agent_id": "a1", "mode": "insights", "insights": []})
    monkeypatch.setattr(online, "data_client", lambda ctx: None)
    monkeypatch.setattr(online, "_source_info", lambda data, batch: (arn, {}))
    batches = [{"batchEvaluationId": "b1", "status": "FAILED", "errorDetails": [said]}]
    monkeypatch.setattr(online.ac, "list_batch_evaluations", lambda data, limit: batches)
    monkeypatch.setattr(online.ac, "get_batch_evaluation", lambda data, batch_id: batches[0])
    monkeypatch.setattr(online.ac, "report_source_arn", lambda batch: arn)
    with SessionLocal() as db:
        run = db.get(EvalRun, "a-run")
        run.dataset_name, run.error = "online:oe-1", said
        db.commit()
    for who, whole in READERS:
        person = getattr(world, who)
        rows = _get(person, "/api/eval/online/oe-1/reports").json()["reports"]
        detail = _get(person, "/api/eval/online/oe-1/reports/b1").json()
        assert {row["origin"] for row in rows} == {"console", "aws_scheduled"}
        for text in (*(row["error"] for row in rows), *detail["error_details"]):
            assert NEEDED in text and (ARN in text) is whole, (who, text)
            assert not [v for v in (ENV["API_TOKEN"], SHAPED) if v in text], (who, text)


@pytest.mark.parametrize("code", ["InternalServerException", "ValidationException", "mount", None])
def test_a_demo_turn_that_fails_is_told_like_any_other(world, monkeypatch, code):
    import app.routers.registry as registry_router

    said = f"{ARN} {NEEDED} {ENV['API_TOKEN']} {SHAPED} {AWS}"
    error = RuntimeError(f"S3 mount failed: {said}" if code == "mount" else said) \
        if code in ("mount", None) else \
        ClientError({"Error": {"Code": code, "Message": said}}, "InvokeHarness")
    monkeypatch.setattr(registry_router, "invoke_agent_text", _fails(error))
    with SessionLocal() as db:
        agent = db.get(Agent, "a1")
        agent.status, agent.arn = "active", "arn:aws:x:us-west-2:1:runtime/r"
        agent.spec = {**agent.spec, "delegation": {"enabled": True}}
        db.commit()
    asked = {"agent_id": "a1", "question": "hi"}
    assert world.viewer.post("/api/registry/a2a-demo", json=asked).status_code == 403
    for who, whole in (("biz", False), ("dev", True)):
        answer = getattr(world, who).post("/api/registry/a2a-demo", json=asked)
        assert answer.status_code == 200 and NEEDED in answer.text, answer.text
        assert ("role/deployer" in answer.text) is whole, answer.text
        assert not [v for v in SECRETS if v in answer.text], answer.text
        if code == "mount":
            assert '"code": "agent.mount_failed"' in answer.text
            assert "could not mount its storage" in answer.text


# ── what the review found ────────────────────────────────────────────────────


def test_a_converted_agent_shows_no_query_string_in_its_code(editable, monkeypatch):
    """The conversion writes a tool's address into the code; only the anchors of the CLI
    export are replaced here."""
    import app.services.harness_convert as hc
    from tests.test_harness_convert import MAIN_PY, PYPROJECT

    with SessionLocal() as db, project_context("shop"):
        db.add(Agent(id="h1", name="h-agent", method="harness", status="active", resource_id="r-h",
                     arn="arn:aws:bedrock-agentcore:us-west-2:111122223333:harness/h",
                     workspace_id=DEFAULT_WORKSPACE_ID,
                     spec={"name": "h-agent", "method": "harness", "system_prompt": "sp",
                           "allowed_tools": ["@docs/search"],
                           "tools": [{"type": "mcp", "name": "docs", "config": {
                               "url": f"https://docs.example.test/mcp?{QUERY}"}}]}))
        db.commit()
    main = MAIN_PY if "mcp_clients = []" in MAIN_PY else MAIN_PY.replace(
        "\napp = ", "\nmcp_clients = []\napp = ", 1)
    monkeypatch.setattr(hc, "export_harness",
                        lambda arn: {"main.py": main, "pyproject.toml": PYPROJECT})
    monkeypatch.setattr(hc, "discover_env", lambda *args: {})
    for graft in ("graft_gateway_softfail", "graft_lazy_gateway_token"):
        monkeypatch.setattr(hc, graft, lambda text: text)
    made = editable.dev.post("/api/agents/h1/convert")
    assert made.status_code == 202, made.text
    twin = made.json()["agent"]["id"]
    assert "fake-query-value-4" in json.dumps(_stored(twin)["code_bundle"])
    for url in (f"/api/agents/{twin}", "/api/agents", "/api/agents/h1/conversions",
                f"/api/agents/{twin}/snapshots/1"):
        assert "fake-query-value-4" not in _get(editable.viewer, url).text, url
        assert "fake-query-value-4" in _get(editable.dev, url).text, url


def test_a_canary_of_code_that_was_shown_cut_keeps_the_stored_code(world):
    """`project.write` starts one, and the form begins with the code as it was shown."""
    from app.optimization import canary_routers
    from app.services.spec_view import Reader

    code = f"KEY = {ENV['API_TOKEN']!r}\nURL = 'https://h.example.test/x?{QUERY}'\nprint(1)\n"
    agent = Agent(id="st", name="s-agent", method="studio", spec={
        "name": "s-agent", "method": "studio", "env": dict(ENV), "code": code, "model_id": "m"})
    member = Reader()
    shown = member.of(agent).spec_out()["code"]
    assert not [v for v in VALUES if v in shown] and "print(1)" in shown

    def candidate(text, reader=member):
        return reader.of(agent).stored_code(text)

    assert candidate(shown) == code  # unchanged: the stored code, whole
    deployer = Reader(deploys=True)
    for reader, edited, refusal in (
            (deployer, shown.replace("print(1)", "print(2)"), "agent.hidden_values"),
            (deployer, shown + f"# {HIDDEN}", "agent.hidden_values"),
            (member, shown.replace("print(1)", "print(2)"), "canary.code_needs_deploy"),
            (member, code, "canary.code_needs_deploy"),  # a right guess of all of it
            (member, "print('new')", "canary.code_needs_deploy")):
        with pytest.raises(AppError) as refused:
            candidate(edited, reader)
        assert refused.value.code == refusal
    assert candidate("print('new')", deployer) == "print('new')"
    assert candidate(code.replace("print(1)", "print(2)"), deployer).endswith("print(2)\n")
    assert canary_routers._resolve_edited_spec.__annotations__["reader"] is Reader


def test_a_releases_difference_shows_nobody_a_value(world):
    with SessionLocal() as db, project_context("shop"):
        bundle = db.get(ReleaseBundle, "a-bundle")
        # the target runs the agent without its tools and its server's arguments
        target = db.get(Agent, "a1")
        target.spec = {**bundle.spec, "tools": [], "mcp": None, "code_bundle": None, "env": {}}
        db.commit()
    for who in ("admin", "dev", "ops", "viewer"):
        diff = _get(getattr(world, who), "/api/promotions/a-promotion").json()["diff"]
        assert {"tools", "mcp", "env"} <= {row["field"] for row in diff}
        assert not [v for v in VALUES if v in json.dumps(diff)], who


def test_a_projects_isolation_shows_a_member_one_sentence(world):
    for url in ("/api/projects/shop/isolation", "/api/projects/shop/isolation/migration",
                f"/api/projects/shop/provisioning?workspace={DEFAULT_WORKSPACE_ID}"):
        whole, cut = _get(world.admin, url).text, _get(world.dev, url).text
        assert "cannot start" in whole and "cannot start" in cut
        assert not [v for v in SECRETS if v in whole]
        assert not [v for v in VALUES if v in cut] and "111122223333" not in cut
    runs = _get(world.admin, "/api/projects/shop/isolation/migration").json()["workspaces"]
    assert ARN in runs[0]["run"]["agents"][0]["error"]


def test_an_old_deploy_hides_what_a_variable_was_then(world):
    detail = _get(world.viewer, "/api/agents/a1").json()["deployments"][1]["stages"][0]["detail"]
    assert detail.startswith("cannot start") and not [v for v in OLD.values() if v in detail]


# ── a field nobody has decided about, in an answer ───────────────────────────

# What these answers hold, by who writes it. `reader`: it goes through services/spec_view.
READER = "reader"
ANSWERS = {
    "agent": {
        READER: "error error_summary spec details_hidden deployment deployments conversions",
        "ids, states, names and what the platform derives": (
            "id name display_name method status arn resource_id registry_record_id version owner "
            "created_by created_by_name system experiment_capability canary_capability "
            "invoke_capability attachment_capability inbound_auth_mode inbound_auth_config "
            "serving_memory old_template created_at updated_at revision studio")},
    "deployment": {READER: "stages", "ids and times":
                   "id agent_id job_id status started_at ended_at"},
    "stage": {READER: "detail", "names and times": "name status started_at ended_at"},
    "job": {READER: "payload error events details_hidden",
            "ids and times": "id type status created_at updated_at"},
    "event": {READER: "msg", "names and times": "ts stage level"},
    "snapshot": {READER: "spec details_hidden", "ids, times and the publisher's note":
                 "seq agent_id aws_version deployment_id created_by note created_at"},
    "promotion": {
        READER: "error stages details_hidden",
        "ids, times, what people wrote and the gates": (
            "id bundle_id bundle source_workspace_id target_workspace_id status requested_by "
            "change_note rollback_note reviewed_by review_note reviewed_at gates job_id "
            "previous_bundle_id started_at finished_at failed_stage action created_at updated_at "
            "target_visible"),
        "promotion.spec_diff, which shows nobody a value": "diff",
        "ids and a flag": "target_agent target_name_taken"},
    "bundle": {"ids, coordinates, scores and the publisher's note": (
        "id agent_id agent_name display_name method snapshot_seq digest artifact evaluation "
        "policy workspace_id created_by note created_at")},
    "canary": {
        READER: "artifacts error details_hidden",
        "ids, states and progress": (
            "id name champion_agent_id champion_agent_name challenger_agent_id "
            "challenger_agent_name source_experiment_id status stage stages running_action "
            "progress created_at early_complete_allowed created_by created_by_name")},
    "experiment": {
        READER: "artifacts error details_hidden",
        "ids, states and progress": (
            "id name agent_id agent_name status stage stages running_action progress created_at "
            "created_by created_by_name")},
    "approval": {READER: "agent_error details_hidden", "ids and states": (
        "approved_by approved_at agent_id agent_name agent_status deployment_id job_id "
        "job_status")},
    "release": {
        READER: "state operation details_hidden",
        "the gate's own records": "agent_id release_mode criteria_set pending records waivers"},
}


def test_every_field_of_an_answer_is_decided(world):
    """A new field here: can it hold a setting's value, or quote one? Then it goes through the
    reader (``services/spec_view``); either way, say so above."""
    principal = _get(world.viewer, "/api/auth/status").json()
    assert principal["username"] == "viewer"
    with SessionLocal() as db, project_context("shop"):
        uid = db.query(User).filter(User.username == "viewer").one().id
        db.add(AssistantConversation(id="cv1", owner="viewer", owner_principal=f"user:{uid}",
                                     title="t", catalog={}, workspace_id=DEFAULT_WORKSPACE_ID))
        db.flush()
        db.add(AssistantProposal(
            id="pp1", workspace_id=DEFAULT_WORKSPACE_ID, conversation_id="cv1", revision=1,
            source="model", status="approved", content={}, content_hash="h", bindings={},
            created_by="viewer", agent_id="a1", job_id="a-job"))
        db.commit()

    def read(url):
        return _get(world.viewer, url).json()

    listed = next(a for a in read("/api/agents")["agents"] if a["id"] == "a1")
    agent, job = read("/api/agents/a1"), read("/api/jobs/a-job")
    promotion = read("/api/promotions/a-promotion")
    found = {
        "agent": [listed, agent, *read("/api/agents/a1/conversions")["conversions"]],
        "deployment": [listed["deployment"], *agent["deployments"]],
        "stage": [s for d in agent["deployments"] for s in d["stages"]],
        "job": [job, *(read(f"/api/jobs/a-{name}") for name in JOBS)], "event": job["events"],
        "snapshot": [read("/api/agents/a1/snapshots/1")],
        "promotion": [promotion, *read("/api/promotions")["promotions"]],
        "bundle": [promotion["bundle"]],
        "canary": [read("/api/runtime-canaries/a-canary")],
        "experiment": [read("/api/experiments/a-exp")],
        "approval": [p["approval"] for p in read(
            "/api/assistant/architect/conversations/cv1")["proposals"]],
        "release": [read("/api/agents/a1/release")],
    }
    assert found.keys() == ANSWERS.keys()
    undecided = {
        name: extra for name, rows in found.items()
        if (extra := sorted({key for row in rows for key in row}
                            - {key for keys in ANSWERS[name].values() for key in keys.split()}))}
    assert undecided == {}


def test_a_jobs_own_state_is_shown_by_name(world):
    """Any kind of job keeps what it likes in its payload: who reads one sentence gets the
    fields the console follows a job by, and no other."""
    for who, hidden in (("viewer", True), ("dev", False)):
        payloads = {n: _get(getattr(world, who), f"/api/jobs/a-{n}").json()["payload"]
                    for n in JOBS}
        assert ("owned" in payloads["purge"], "assistant" in payloads["pinned"],
                "later" in payloads["pinned"]) == ((False,) * 3 if hidden else (True,) * 3)
        assert payloads["purge"]["step"]["key"] == "agent"
        assert payloads["migration"]["agents"][0]["agent_id"] == "a1"
