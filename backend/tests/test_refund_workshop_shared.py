"""The refund lab on a shared, production-mode console. No live AWS in this suite.

A shared console keeps its own artifacts bucket (packages, skills and KB files of
other labs) and its production login. The lab opens there only for a complete
binding that names its business project and department; its data bucket stays the
instructor's ``<prefix>-data`` bucket and is checked for ownership, never written.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.deployer import input_contract, pipeline, zip_runtime
from app.main import create_app
from app.models.ledger import Agent, Workspace
from app.models.projects import Project, ProjectMember, ProjectWorkspace
from app.schemas.agent import AgentSpec
from app.services import access, agent_iam, aws_context
from app.services import refund_workshop as lab
from app.services import users as users_service
from app.services.agentcore import client
from app.services.workspace import WorkspaceContext, context_for_workspace
from tests.conftest import TEST_DEPARTMENT
from tests.test_refund_workshop import CONFIG, DATA, SPEC, RoleInventory

SHARED_BUCKET = "launchpad-artifacts-" + CONFIG.account_id + "-" + CONFIG.region
SHARED = DATA | {"department_id": TEST_DEPARTMENT}
PASSWORD = "s3cret-pass"
PEER = ("127.0.0.1", 4321)


def _seed(artifacts: str, department: str | None = TEST_DEPARTMENT) -> None:
    with SessionLocal() as db:
        ws = db.get(Workspace, "default")
        ws.resources = {"artifacts_bucket": artifacts}
        ws.account_id = CONFIG.account_id
        ws.region = CONFIG.region
        for pid in (CONFIG.project_id, "shop-b"):
            db.add(Project(id=pid, name=pid, department_id=department))
            db.add(ProjectWorkspace(project_id=pid, workspace_id="default"))
        db.commit()


@pytest.fixture
def shared(monkeypatch):
    s = SimpleNamespace(
        run_mode="prod",
        per_agent_execution_roles=True,
        refund_workshop=dict(SHARED),
        account_id=CONFIG.account_id,
        region=CONFIG.region,
        auth_password=SecretStr(PASSWORD),
    )
    monkeypatch.setattr(lab, "get_settings", lambda: s)
    _seed(SHARED_BUCKET)
    with project_context(CONFIG.project_id):
        yield s


def ws_view(artifacts: str = SHARED_BUCKET):
    return SimpleNamespace(
        account_id=CONFIG.account_id,
        region=CONFIG.region,
        id="default",
        resources={"artifacts_bucket": artifacts},
    )


# ── when the lab opens ────────────────────────────────────────────────────────


def test_prod_opens_only_for_a_complete_binding(shared):
    assert lab.classroom(ws_view(), CONFIG.project_id)["enabled"]
    # the lab's own data bucket is the instructor's, apart from the shared artifacts
    assert lab.configured(CONFIG.account_id, CONFIG.region, CONFIG.project_id).bucket == (
        CONFIG.prefix + "-data"
    )
    shared.refund_workshop = {}
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]
    # a Dev binding (no department) copied onto a production console stays closed
    shared.refund_workshop = dict(DATA)
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]
    shared.refund_workshop = SHARED | {"department_id": "other-dept"}
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]
    shared.refund_workshop = SHARED | {"department_id": "Not A Slug"}
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]


def test_prod_needs_the_console_login(shared):
    shared.auth_password = None
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]
    shared.auth_password = SecretStr("")
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]


def test_prod_keeps_the_project_and_workspace_checks(shared):
    assert not lab.classroom(ws_view(), "shop-b")["enabled"]
    assert not lab.classroom(ws_view(), "default")["enabled"]
    assert not lab.classroom(ws_view(""), CONFIG.project_id)["enabled"]
    with SessionLocal() as db:
        db.get(Workspace, "default").resources = {}
        db.commit()
    assert lab.configured(CONFIG.account_id, CONFIG.region, CONFIG.project_id) is None


def test_prod_refuses_a_project_outside_the_department(shared):
    with SessionLocal() as db:
        db.get(Project, CONFIG.project_id).department_id = None
        db.commit()
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]


def test_dev_still_requires_the_lab_bucket_as_artifacts(monkeypatch):
    s = SimpleNamespace(
        run_mode="dev",
        per_agent_execution_roles=True,
        refund_workshop=dict(DATA),
        account_id=CONFIG.account_id,
        region=CONFIG.region,
    )
    monkeypatch.setattr(lab, "get_settings", lambda: s)
    _seed(SHARED_BUCKET, department=None)
    assert not lab.classroom(ws_view(), CONFIG.project_id)["enabled"]
    with SessionLocal() as db:
        db.get(Workspace, "default").resources = {"artifacts_bucket": CONFIG.bucket}
        db.commit()
    assert lab.classroom(ws_view(CONFIG.bucket), CONFIG.project_id)["enabled"]
    # a department in a Dev binding narrows it too
    s.refund_workshop = DATA | {"department_id": "other-dept"}
    assert not lab.classroom(ws_view(CONFIG.bucket), CONFIG.project_id)["enabled"]


# ── which bucket each read and write uses ─────────────────────────────────────


def test_runtime_reads_the_lab_bucket_and_role_has_no_s3(shared):
    spec = AgentSpec(**SPEC)
    env = lab.runtime_env(spec, "default", {"artifacts_bucket": SHARED_BUCKET})
    assert env["RW_CONTROL_BUCKET"] == CONFIG.bucket != SHARED_BUCKET
    ctx = agent_iam.RoleContext(
        account_id=CONFIG.account_id,
        region=CONFIG.region,
        artifacts_bucket=SHARED_BUCKET,
        ecr_repo_arn="",
    )
    doc = json.dumps(agent_iam.policy_document(spec, ctx))
    assert "s3:" not in doc and SHARED_BUCKET not in doc and CONFIG.bucket not in doc
    with pytest.raises(AppError):
        lab.runtime_env(spec, "default", {})


class Bucket:
    def __init__(self):
        self.tags = [{"Key": "RefundLab", "Value": "owner-token"}]
        self.block = dict.fromkeys(
            ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"),
            True,
        )
        self.calls = []

    def get_bucket_tagging(self, **kw):
        self.calls.append(("tags", kw))
        return {"TagSet": self.tags}

    def get_public_access_block(self, **kw):
        self.calls.append(("block", kw))
        return {"PublicAccessBlockConfiguration": self.block}


def _gateway_stubs(monkeypatch):
    context = {"connectionMappings": [{"connectionId": CONFIG.connection_id}]}
    monkeypatch.setattr(aws_context, "active_detail", lambda *_: context)
    monkeypatch.setattr(
        aws_context,
        "resolve_sources",
        lambda *_: ([{"kind": "knowledge_base", "arn": CONFIG.kb}], []),
    )
    schema = {
        "properties": {"amount_fen": {"type": "integer"}, "order_id": {"type": "string"}},
        "required": ["amount_fen", "order_id"],
    }
    fn = {
        "lambdaArn": (
            f"arn:aws:lambda:{CONFIG.region}:{CONFIG.account_id}:function:{CONFIG.prefix}-tool"
        ),
        "toolSchema": {"inlinePayload": [{"name": "refund", "inputSchema": schema}]},
    }
    ctl = SimpleNamespace(
        get_gateway=lambda **kw: dict(
            status="READY",
            authorizerType="AWS_IAM",
            gatewayArn=CONFIG.base + ":gateway/" + CONFIG.gateway_id,
            protocolType="MCP",
            policyEngineConfiguration={
                "arn": CONFIG.base + ":policy-engine/" + CONFIG.engine_id
            },
        ),
        list_gateway_targets=lambda **kw: {"items": [{"targetId": "one"}]},
        get_gateway_target=lambda **kw: {
            "name": "shop",
            "status": "READY",
            "targetConfiguration": {"mcp": {"lambda": fn}},
        },
    )
    monkeypatch.setattr(client, "control_client", lambda _: ctl)


@pytest.mark.parametrize("case", ["ok", "untagged", "blank_tag", "public", "unreadable"])
def test_prod_binding_checks_the_lab_bucket_owner(shared, monkeypatch, case):
    _gateway_stubs(monkeypatch)
    bucket = Bucket()
    if case == "untagged":
        bucket.tags = [{"Key": "Other", "Value": "x"}]
    if case == "blank_tag":
        bucket.tags = [{"Key": "RefundLab", "Value": ""}]
    if case == "public":
        bucket.block["RestrictPublicBuckets"] = False
    if case == "unreadable":
        from botocore.exceptions import ClientError

        def denied(**kw):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetBucketTagging")

        bucket.get_bucket_tagging = denied
    services = []
    ws = ws_view()
    ws.client = lambda service, *a, **k: services.append(service) or bucket
    spec = AgentSpec(**SPEC)
    if case == "ok":
        lab.validate_binding(spec, ws)
        assert services and set(services) == {"s3"}
        for _, kw in bucket.calls:
            assert kw == {"Bucket": CONFIG.bucket, "ExpectedBucketOwner": CONFIG.account_id}
    else:
        with pytest.raises(AppError):
            lab.validate_binding(spec, ws)


def test_dev_binding_does_not_read_the_bucket(monkeypatch):
    s = SimpleNamespace(
        run_mode="dev",
        per_agent_execution_roles=True,
        refund_workshop=dict(DATA),
        account_id=CONFIG.account_id,
        region=CONFIG.region,
    )
    monkeypatch.setattr(lab, "get_settings", lambda: s)
    _seed(CONFIG.bucket, department=None)
    _gateway_stubs(monkeypatch)
    ws = ws_view(CONFIG.bucket)
    ws.client = lambda *a, **k: pytest.fail("Dev binding read S3")
    with project_context(CONFIG.project_id):
        lab.validate_binding(AgentSpec(**SPEC), ws)


@pytest.fixture
def enrolled(shared):
    with SessionLocal() as db:
        agent = Agent(
            name=SPEC["name"],
            method="zip_runtime",
            project_id=CONFIG.project_id,
            workspace_id="default",
            spec=AgentSpec(**SPEC).model_dump(),
            status="active",
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)
        db.expunge(agent)
        return agent


def test_package_and_runtime_use_the_shared_artifacts_bucket(enrolled, shared, monkeypatch,
                                                            tmp_path):
    ws = context_for_workspace("default")
    iam = RoleInventory()
    uploads = []
    s3 = SimpleNamespace(upload_file=lambda path, bucket, key: uploads.append((bucket, key)))
    monkeypatch.setattr(
        WorkspaceContext, "client", lambda self, service, *a, **k: s3 if service == "s3" else iam
    )
    monkeypatch.setattr(zip_runtime, "get_settings", lambda: shared)
    monkeypatch.setattr(zip_runtime, "control_client", lambda _: object())
    monkeypatch.setattr(lab, "validate_binding", lambda *_: None)
    archive = tmp_path / "package.zip"
    archive.write_bytes(b"zip")
    monkeypatch.setattr(zip_runtime, "build_agent_zip", lambda *a, **k: (Path(archive), None))
    monkeypatch.setattr(input_contract, "record_input_contract", lambda *a, **k: None)
    with SessionLocal() as db:
        row = db.get(Agent, enrolled.id)
        dep, job = pipeline.create_deployment(db, row, mode="create")
        args = row.id, dep.id, job.id, ws
        zip_runtime._stage_package(pipeline.StageContext(*args, scratch={"code": "x"}), row)
        zip_runtime._stage_provision(pipeline.StageContext(*args), row)
    key = f"agents/{CONFIG.prefix}-agent/deployment_package.zip"
    assert uploads == [(SHARED_BUCKET, key)]
    calls = []

    class Dispatched(Exception):
        pass

    def record(*a, **kw):
        calls.append(kw)
        raise Dispatched

    monkeypatch.setattr(zip_runtime.rt, "create_code_runtime", record)
    ctx = pipeline.StageContext(*args, scratch={"mode": "create"})
    with pytest.raises(Dispatched):
        zip_runtime._stage_deploy(ctx, enrolled)
    assert calls[0]["s3_bucket"] == SHARED_BUCKET and calls[0]["s3_key"] == key
    assert calls[0]["environment"]["RW_CONTROL_BUCKET"] == CONFIG.bucket
    policy = json.dumps(next(iter(iam.policies.values())))
    assert "s3:" not in policy


# ── through the production login ──────────────────────────────────────────────


@pytest.fixture
def prod_app(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "prod")
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", "operator")
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", PASSWORD)
    monkeypatch.setenv("LAUNCHPAD_ALLOW_OPEN_CONSOLE", "false")
    monkeypatch.setenv("LAUNCHPAD_ACCOUNT_ID", CONFIG.account_id)
    monkeypatch.setenv("LAUNCHPAD_REGION", CONFIG.region)
    monkeypatch.setenv("LAUNCHPAD_PER_AGENT_EXECUTION_ROLES", "true")
    monkeypatch.setenv("LAUNCHPAD_REFUND_WORKSHOP", json.dumps(SHARED))
    get_settings.cache_clear()
    _seed(SHARED_BUCKET)
    yield create_app()
    get_settings.cache_clear()


def _person(app, name: str, project: str | None, role_key: str = "developer") -> TestClient:
    with SessionLocal() as db:
        user, _ = users_service.create_user(
            db, username=name, email=f"{name}@acme-corp.com", role="member",
            password="sufficient-pass", workspaces=["default"], created_by="test",
        )
        user.expires_at = datetime.now(UTC) + timedelta(days=7)
        if project:
            db.add(ProjectMember(project_id=project, user_id=user.id, role_key=role_key))
        access.bump_epoch(db)
        db.commit()
    browser = TestClient(app, base_url="https://testserver", client=PEER)
    res = browser.post("/api/auth/login", json={"username": name, "password": "sufficient-pass"})
    assert res.status_code == 200, res.text
    return browser


def test_prod_login_and_project_roles_gate_the_lab(prod_app):
    lab_header = {"X-Project": CONFIG.project_id}
    anonymous = TestClient(prod_app, base_url="https://testserver", client=PEER)
    assert anonymous.get("/api/refund-workshop", headers=lab_header).status_code == 401
    assert anonymous.post("/api/agents", json=SPEC, headers=lab_header).status_code == 401

    learner = _person(prod_app, "lena", CONFIG.project_id)
    res = learner.get("/api/refund-workshop", headers=lab_header)
    assert res.status_code == 200, res.text
    assert res.json()["enabled"] and res.json()["name"] == CONFIG.prefix + "-agent"

    viewer = _person(prod_app, "vic", CONFIG.project_id, role_key="viewer")
    assert viewer.get("/api/refund-workshop", headers=lab_header).status_code == 403
    reader = _person(prod_app, "sam", CONFIG.project_id, role_key="sme")
    assert reader.post("/api/agents", json=SPEC, headers=lab_header).status_code == 403

    outsider = _person(prod_app, "otto", "shop-b")
    assert outsider.get("/api/refund-workshop", headers=lab_header).status_code in (403, 404)
    res = outsider.get("/api/refund-workshop", headers={"X-Project": "shop-b"})
    assert res.status_code == 200 and res.json() == {"enabled": False}


def test_binding_dump_stays_a_mapping_of_strings():
    # serve.py feeds Lab.model_dump_json() back into Settings.refund_workshop
    unset = {"agent_role_boundary_arn": ""}
    assert json.loads(lab.Lab(**DATA).model_dump_json()) == DATA | unset
    assert json.loads(lab.Lab(**SHARED).model_dump_json()) == SHARED | unset
    for binding in (DATA, SHARED):
        dumped = json.loads(lab.Lab(**binding).model_dump_json())
        assert all(isinstance(v, str) for v in dumped.values())


def test_importing_the_service_leaves_the_database_unbound():
    # serve.py imports the binding model, then points the database at the lab's own
    import subprocess
    import sys

    from app.models.projects import PROJECT_ID_PATTERN

    assert lab.DEPARTMENT_ID_PATTERN == PROJECT_ID_PATTERN
    code = "import sys, app.services.refund_workshop; sys.exit('app.core.db' in sys.modules)"
    backend = Path(__file__).parents[1]
    assert subprocess.run([sys.executable, "-c", code], cwd=backend).returncode == 0
