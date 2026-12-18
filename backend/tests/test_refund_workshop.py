"""The opt-in Dev workflow never uses live AWS in this suite."""

import json
import types
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.deployer import pipeline, zip_runtime
from app.models.ledger import Agent, Job, Workspace
from app.models.network import NetworkProfile
from app.models.projects import Project, ProjectWorkspace
from app.schemas.agent import AgentSpec
from app.services import agent_iam, aws_context, invoke, network_preflight, projects
from app.services import refund_workshop as lab
from app.services.agentcore import client
from app.services.workspace import WorkspaceContext, context_for_workspace
from app.templates.strands_agent import render_main_py

DATA = dict(
    account_id="1" * 12,
    region="us-west-2",
    project_id="shop-a",
    prefix="rw90-aaaaaaaaaaaa",
    connection_id="conn-synthetic",
    knowledge_base_id="K" * 10,
    gateway_id="rw90-aaaaaaaaaaaa-refund-abcdefghij",
    engine_id="test_engine_1",
)
CONFIG = lab.Lab(**DATA)
SPEC = dict(
    name=CONFIG.prefix + "-agent",
    method="zip_runtime",
    model_id=lab.recipe_template()["runtime"]["model_id"],
    system_prompt="Consult the selected Context.",
    strands_harness=True,
    refund_workshop=True,
    memory={"short_term": False, "long_term": False},
    inbound_auth={"mode": "iam"},
    filesystem={"session_storage": None, "s3_files": [], "efs": []},
    agent_context={
        "agent_context_id": "ac-synthetic",
        "tools": ["AgenticRetrieveStream"],
        "sources": [{"kind": "knowledge_base", "arn": CONFIG.kb}],
    },
)


@pytest.fixture
def lab_env(monkeypatch):
    s = SimpleNamespace(
        run_mode="dev",
        per_agent_execution_roles=True,
        refund_workshop=DATA,
        account_id=CONFIG.account_id,
        region=CONFIG.region,
    )
    monkeypatch.setattr(lab, "get_settings", lambda: s)
    with SessionLocal() as db:
        ws = db.get(Workspace, "default")
        ws.resources = {"artifacts_bucket": CONFIG.bucket}
        ws.account_id = CONFIG.account_id
        ws.region = CONFIG.region
        for pid in (CONFIG.project_id, "shop-b"):
            db.add(Project(id=pid, name=pid))
            db.add(ProjectWorkspace(project_id=pid, workspace_id="default"))
        db.commit()
    with project_context(CONFIG.project_id):
        yield s


def workspace():
    return SimpleNamespace(
        account_id=CONFIG.account_id,
        region=CONFIG.region,
        id="default",
        resources={"artifacts_bucket": CONFIG.bucket},
    )


@pytest.mark.parametrize(
    "values",
    [
        {"method": "harness"},
        {"network": {"subnets": ["subnet"], "security_groups": ["sg"]}},
        {
            "runtime_config": {
                "platform_version": "V2",
                "billing_model": "committed_baseline",
                "minimum_memory_mib": 1024,
            }
        },
        {"strands_harness": False},
        {"protocol": "a2a"},
        {"env": {"RW_REFUND_GATEWAY": "other"}},
        {"requirements": ["other==1.0"]},
        {"code": "print(1)"},
        {"model_id": "different"},
        {"model_source": "mantle"},
        {"memory": {"short_term": True}},
        {"filesystem": {"session_storage": {"mount_path": "/mnt/x"}}},
        {"agent_context": None},
        {"agent_context": {"agent_context_id": "ac-1", "via": "gateway"}},
        {"agent_context": {"agent_context_id": "ac-1", "tools": ["ExecuteSql"]}},
        {"tools": [{"type": "gateway", "name": "arbitrary"}]},
        {"toolkits": ["hr_assistant"]},
    ],
)
def test_classroom_refuses_additional_capabilities(values):
    with pytest.raises(ValidationError):
        AgentSpec(**(SPEC | values))


def test_recipe_has_no_live_bindings(lab_env):
    result = lab.classroom(workspace(), CONFIG.project_id)
    assert result["enabled"]
    raw = json.dumps(result["recipe"])
    for value in [*DATA.values(), "ac-synthetic", "arn:aws:", "source_code", "client_secret"]:
        assert value not in raw
    assert "documents" in result["recipe"] and "cases" in result["recipe"]
    assert not lab.classroom(workspace(), "default")["enabled"]
    lab_env.run_mode = "prod"
    assert not lab.classroom(workspace(), CONFIG.project_id)["enabled"]


def test_only_scoped_grants_and_only_attached_kb(lab_env):
    ctx = agent_iam.RoleContext(
        account_id=CONFIG.account_id,
        region=CONFIG.region,
        artifacts_bucket=CONFIG.bucket,
        ecr_repo_arn="",
    )
    spec = AgentSpec(**SPEC)
    doc = agent_iam.policy_document(spec, ctx)
    grants = {s["Sid"]: s for s in doc["Statement"]}
    assert set(grants) == {
        "BedrockModels",
        "AgentContextRead",
        "AgentContextMcp",
        "AgentContextKb",
        "WorkshopRefund",
        "Telemetry",
    }
    assert grants["WorkshopRefund"]["Resource"] == [CONFIG.base + ":gateway/" + CONFIG.gateway_id]
    assert grants["AgentContextKb"]["Resource"] == [CONFIG.kb]
    assert (
        grants["AgentContextMcp"]["Condition"]["StringEquals"]["aws:RequestedRegion"]
        == CONFIG.region
    )
    assert all("rw90_aaaaaaaaaaaa_agent_" in r for r in grants["Telemetry"]["Resource"])
    assert "s3:" not in json.dumps(doc) and "secretsmanager:" not in json.dumps(doc)
    spec.agent_context.sources[0].arn = CONFIG.kb + "-foreign"
    with pytest.raises(AppError):
        agent_iam.policy_document(spec, ctx)


def test_binding_refuses_drift(lab_env, monkeypatch):
    ws = workspace()
    context = {"connectionMappings": [{"connectionId": CONFIG.connection_id}]}
    monkeypatch.setattr(aws_context, "active_detail", lambda *_: context)
    monkeypatch.setattr(
        aws_context,
        "resolve_sources",
        lambda *_: ([{"kind": "knowledge_base", "arn": CONFIG.kb}], []),
    )
    gw = dict(
        status="READY",
        authorizerType="AWS_IAM",
        gatewayArn=CONFIG.base + ":gateway/" + CONFIG.gateway_id,
        protocolType="MCP",
        policyEngineConfiguration={"arn": CONFIG.base + ":policy-engine/" + CONFIG.engine_id},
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
    targets = [{"targetId": "one"}]
    ctl = SimpleNamespace(
        get_gateway=lambda **kw: gw,
        list_gateway_targets=lambda **kw: {"items": targets},
        get_gateway_target=lambda **kw: {
            "name": "shop",
            "status": "READY",
            "targetConfiguration": {"mcp": {"lambda": fn}},
        },
    )
    monkeypatch.setattr(client, "control_client", lambda _: ctl)
    spec = AgentSpec(**SPEC)
    lab.validate_binding(spec, ws)
    targets.append({"targetId": "two"})
    with pytest.raises(AppError):
        lab.validate_binding(spec, ws)
    targets.pop()
    schema["properties"]["amount_fen"]["type"] = "number"
    with pytest.raises(AppError):
        lab.validate_binding(spec, ws)
    schema["properties"]["amount_fen"]["type"] = "integer"
    context["connectionMappings"].append({"connectionId": "other"})
    with pytest.raises(AppError):
        lab.validate_binding(spec, ws)


def test_disabled_by_default_and_wrong_environment(lab_env):
    for account, region, project in [
        ("2" * 12, CONFIG.region, CONFIG.project_id),
        (CONFIG.account_id, "eu-west-1", CONFIG.project_id),
        (CONFIG.account_id, CONFIG.region, "other"),
    ]:
        with pytest.raises(AppError):
            lab.bound(AgentSpec(**SPEC), account, region, project)
    ws = workspace()
    env = lab.runtime_env(AgentSpec(**SPEC), ws.id, ws.resources)
    assert env["RW_REFUND_GATEWAY"] == CONFIG.gateway_id
    lab_env.refund_workshop = {}
    with pytest.raises(AppError):
        lab.runtime_env(AgentSpec(**SPEC), ws.id, ws.resources)


def test_plain_runtime_is_unchanged():
    plain = AgentSpec(**(SPEC | {"refund_workshop": False}))
    assert "check_private_sample" not in render_main_py(plain)
    assert "refund_workshop" not in plain.model_dump()


def test_rendered_lab_factory_with_real_sdk(lab_env, monkeypatch):
    pytest.importorskip("strands_harness")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("LAUNCHPAD_MEMORY_ID", raising=False)
    m = types.ModuleType("synthetic_agent")
    m.__file__ = "main.py"
    exec(render_main_py(AgentSpec(**SPEC)), m.__dict__)

    @m.tool
    def context___AgenticRetrieveStream(query: str) -> str:
        """Synthetic retrieval."""
        return query

    agent = m.build_agent("tester", "test", extra_tools=[context___AgenticRetrieveStream])
    assert set(agent.tool_names) == {
        "refund",
        "check_private_sample",
        "context___AgenticRetrieveStream",
    }


@pytest.fixture
def enrolled(lab_env):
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


def test_transfer_refuses_lab_even_without_context_governance(enrolled):
    with SessionLocal() as db:
        source = db.get(Project, CONFIG.project_id)
        with pytest.raises(AppError, match="workshop"):
            projects.transfer_agent(
                db, SimpleNamespace(username="admin"), source, enrolled.id, "shop-b"
            )
        assert db.get(Agent, enrolled.id).project_id == CONFIG.project_id


@pytest.mark.parametrize(
    "case",
    [
        "same",
        "ordinary",
        "moved",
        "caller",
        "workspace",
        "account",
        "bucket",
        "revoked",
        "disabled",
        "isolated",
        "tier",
        "missing_context",
        "unbound",
        "no_project",
    ],
)
def test_direct_invocation_guard_precedes_both_dispatches(enrolled, lab_env, monkeypatch, case):
    seen = []
    monkeypatch.setattr(invoke, "_dispatch_invoke", lambda *a, **k: seen.append("text") or {})
    monkeypatch.setattr(invoke, "_invoke_agent_events", lambda *a, **k: seen.append("sse") or [])
    ws = context_for_workspace("default")
    caller = CONFIG.project_id
    if case == "moved":
        enrolled.project_id = caller = "shop-b"
    if case == "caller":
        caller = "shop-b"
    if case == "no_project":
        caller = None
    if case == "workspace":
        ws = WorkspaceContext(ws.account_id, ws.region, ws.resources, id="other")
    if case == "account":
        ws = WorkspaceContext("2" * 12, ws.region, ws.resources)
    if case == "bucket":
        ws.resources.clear()
    if case == "missing_context":
        enrolled.spec.pop("agent_context")
    if case in ("revoked", "ordinary"):
        lab_env.refund_workshop = {}
    if case == "ordinary":
        enrolled.spec.pop("refund_workshop")
    if case == "disabled":
        lab_env.per_agent_execution_roles = False
    with SessionLocal() as db:
        if case == "tier":
            db.get(Workspace, ws.id).tier = "staging"
        if case == "isolated":
            db.get(Project, caller).settings = {"isolation": {"mode": "isolated"}}
        if case == "unbound":
            db.delete(db.get(ProjectWorkspace, (caller, ws.id)))
        db.commit()
    if case in ("tier", "isolated", "unbound"):
        assert not lab.classroom(ws, caller)["enabled"]
    with project_context(caller):
        for fn in (invoke.invoke_agent_text, invoke.invoke_agent_events):
            if case in ("same", "ordinary"):
                list(fn(enrolled, "test", workspace=ws))
            else:
                with pytest.raises(AppError):
                    list(fn(enrolled, "test", workspace=ws))
                assert seen == []
    if case in ("same", "ordinary"):
        assert seen == ["text", "sse"]


def test_vpc_uses_profile_and_gateway_preflight(lab_env):
    spec = AgentSpec(**SPEC, network={"profile_id": "np-shop"})
    with SessionLocal() as db:
        db.add(
            NetworkProfile(
                id="np-shop",
                workspace_id="default",
                name="shop",
                subnet_ids=["a", "b"],
                security_group_ids=["sg"],
            )
        )
        db.commit()
    assert zip_runtime.spec_vpc(spec, "default") == {
        "subnets": ["a", "b"],
        "security_groups": ["sg"],
    }
    assert "gateway" in network_preflight.features_of_spec(spec.model_dump())


def _boundary(arn):
    return {"PermissionsBoundaryType": "PermissionsBoundaryPolicy", "PermissionsBoundaryArn": arn}


class RoleInventory:
    def __init__(self):
        self.role = {}
        self.policies = {}
        self.attached = []
        self.truncated = False
        self.reads = 0

    def create_role(self, **kwargs):
        self.role = {
            "RoleId": "stable-id",
            "Arn": f"arn:aws:iam::{CONFIG.account_id}:role/{kwargs['RoleName']}",
            "Tags": kwargs["Tags"],
            "AssumeRolePolicyDocument": json.loads(kwargs["AssumeRolePolicyDocument"]),
        }
        if "PermissionsBoundary" in kwargs:
            self.role["PermissionsBoundary"] = _boundary(kwargs["PermissionsBoundary"])
        return {"Role": self.role}

    def put_role_permissions_boundary(self, **kwargs):
        self.role["PermissionsBoundary"] = _boundary(kwargs["PermissionsBoundary"])

    def tag_role(self, **kwargs):
        pass

    def get_role(self, **kwargs):
        self.reads += 1
        return {"Role": self.role}

    def list_attached_role_policies(self, **kwargs):
        return {"AttachedPolicies": self.attached, "IsTruncated": self.truncated}

    def list_role_policies(self, **kwargs):
        return {"PolicyNames": list(self.policies), "IsTruncated": False}

    def put_role_policy(self, **kwargs):
        self.policies[kwargs["PolicyName"]] = json.loads(kwargs["PolicyDocument"])

    def get_role_policy(self, **kwargs):
        return {"PolicyDocument": self.policies[kwargs["PolicyName"]]}

    def delete_role_policy(self, **kwargs):
        self.policies.pop(kwargs["PolicyName"], None)


@pytest.mark.parametrize("mode", ["create", "update"])
@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "vpc",
        "unavailable",
        "replacement",
        "trust",
        "boundary",
        "inline",
        "extra",
        "attached",
        "ownership",
        "truncated",
        "missing_pin",
        "wrong_arn",
    ],
)
def test_deploy_rechecks_provisioned_role_after_restart(
    enrolled,
    lab_env,
    monkeypatch,
    mode,
    case,
):
    ws = context_for_workspace("default")
    iam = RoleInventory()
    monkeypatch.setattr(WorkspaceContext, "client", lambda *a, **k: iam)
    monkeypatch.setattr(zip_runtime, "get_settings", lambda: lab_env)
    monkeypatch.setattr(zip_runtime, "control_client", lambda _: object())
    monkeypatch.setattr(lab, "validate_binding", lambda *_: None)
    monkeypatch.setattr(zip_runtime.rt, "get_runtime", lambda *_: {})
    monkeypatch.setattr(zip_runtime, "runtime_update_mounts", lambda *a, **k: [])
    with SessionLocal() as db:
        row = db.get(Agent, enrolled.id)
        if case == "vpc":
            db.add(
                NetworkProfile(
                    id="np-shop",
                    workspace_id="default",
                    name="shop",
                    subnet_ids=["a", "b"],
                    security_group_ids=["sg"],
                )
            )
            row.spec = {**row.spec, "network": {"profile_id": "np-shop"}}
        if mode == "update":
            row.resource_id = "existing"
        dep, job = pipeline.create_deployment(db, row, mode=mode)
        args = row.id, dep.id, job.id, ws
        zip_runtime._stage_provision(pipeline.StageContext(*args), row)
    if case == "missing_pin":
        with SessionLocal() as db:
            job = db.get(Job, args[2])
            job.payload = {"agent_id": args[0], "deployment_id": args[1], "mode": mode}
            db.commit()
    if case == "unavailable":

        def fail(**kw):
            raise AppError("unavailable", "IAM unavailable")

        monkeypatch.setattr(iam, "get_role", fail)
    if case == "replacement":
        iam.role["RoleId"] = "same-name-new-id"
    if case == "wrong_arn":
        iam.role["Arn"] += "-other"
    if case == "trust":
        iam.role["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = "*"
    if case == "boundary":
        iam.role["PermissionsBoundary"] = {"PermissionsBoundaryArn": "other"}
    if case == "inline":
        next(iter(iam.policies.values()))["Statement"][0]["Resource"] = "*"
    if case == "extra":
        iam.policies["extra"] = {}
    if case == "attached":
        iam.attached.append({"PolicyArn": "other"})
    if case == "ownership":
        iam.role["Tags"] = []
    iam.truncated = case == "truncated"
    calls = []

    class Dispatched(Exception):
        pass

    def record(*args, **kw):
        calls.append(kw)
        raise Dispatched

    monkeypatch.setattr(zip_runtime.rt, "create_code_runtime", record)
    monkeypatch.setattr(zip_runtime.rt, "update_code_runtime", record)
    ctx = pipeline.StageContext(*args, scratch={"mode": mode})
    iam.reads = 0
    if case in ("ok", "vpc"):
        with pytest.raises(Dispatched):
            zip_runtime._stage_deploy(ctx, enrolled)
        assert iam.reads and calls[0]["role_arn"] == iam.role["Arn"]
        actual = zip_runtime.rt._network_configuration(calls[0]["vpc"])
        expected = {"networkMode": "PUBLIC"}
        if case == "vpc":
            expected = {
                "networkMode": "VPC",
                "networkModeConfig": {"subnets": ["a", "b"], "securityGroups": ["sg"]},
            }
        assert actual == expected
    else:
        with pytest.raises(AppError):
            zip_runtime._stage_deploy(ctx, enrolled)
        assert not calls


def test_lab_has_no_alternate_rollout_or_template_path(enrolled):
    from app.optimization.service import canary_capability, experiment_capability
    from app.services import agent_tools, delegation, marketplace

    for eligibility in (agent_tools.eligibility, delegation.eligibility):
        assert eligibility(enrolled) == "workshop"

    for capability in (experiment_capability, canary_capability):
        decision = capability(enrolled)
        assert not decision["eligible"] and decision["reason_code"] == "refund-workshop"
    with SessionLocal() as db, pytest.raises(AppError, match="recipe"):
        marketplace.publish(
            db, enrolled, workspace_id="default", title="Test", summary="", published_by=None
        )


def test_new_direct_binding_requires_explicit_identity(lab_env):
    from app.services import context_gateway

    with SessionLocal() as db, pytest.raises(AppError, match="Agent identity"):
        context_gateway.bind(db, workspace(), AgentSpec(**SPEC), per_agent_roles=True)


BOUNDARY = f"arn:aws:iam::{CONFIG.account_id}:policy/launchpad-permissions-boundary"


class RecordingInventory(RoleInventory):
    """Records every IAM write; `existing` makes CreateRole report EntityAlreadyExists."""

    def __init__(self, existing=None):
        super().__init__()
        self.writes = []
        self.existing = existing

    def create_role(self, **kwargs):
        self.writes.append(("create_role", kwargs))
        if self.existing is not None:
            raise RuntimeError("EntityAlreadyExists: role exists")
        return super().create_role(**kwargs)

    def update_assume_role_policy(self, **kwargs):
        self.writes.append(("update_assume_role_policy", kwargs))
        self.role["AssumeRolePolicyDocument"] = json.loads(kwargs["PolicyDocument"])

    def put_role_permissions_boundary(self, **kwargs):
        self.writes.append(("put_role_permissions_boundary", kwargs))
        super().put_role_permissions_boundary(**kwargs)

    def put_role_policy(self, **kwargs):
        self.writes.append(("put_role_policy", kwargs))
        super().put_role_policy(**kwargs)


def _ctx():
    return agent_iam.RoleContext(
        account_id=CONFIG.account_id,
        region=CONFIG.region,
        artifacts_bucket=CONFIG.bucket,
        ecr_repo_arn="",
    )


def _existing(iam, agent, spec, boundary=None):
    """A role a previous, interrupted provision left complete (same RoleId)."""
    name = agent_iam.role_name_for(agent.name, agent.id)
    iam.role = {
        "RoleId": "stable-id",
        "Arn": f"arn:aws:iam::{CONFIG.account_id}:role/{name}",
        "Tags": [
            {"Key": agent_iam.MANAGED_TAG_KEY, "Value": agent.id},
            {"Key": "launchpad:managed", "Value": "true"},
        ],
        "AssumeRolePolicyDocument": agent_iam.trust_policy(_ctx()),
    }
    if boundary:
        iam.role["PermissionsBoundary"] = _boundary(boundary)
    iam.policies[agent_iam.capability_policy_name(agent.name)] = agent_iam.policy_document(
        spec, _ctx()
    )
    iam.existing = True


def _provision(iam, agent):
    pins = []
    arn = agent_iam.ensure_role(
        iam, agent, AgentSpec(**SPEC), _ctx(), pin_role=pins.append
    )
    return arn, pins


def _names(iam):
    return [name for name, _ in iam.writes]


def test_unset_boundary_creates_and_verifies_a_role_without_one(enrolled):
    iam = RecordingInventory()
    arn, pins = _provision(iam, enrolled)
    assert pins == ["stable-id"] and arn == iam.role["Arn"]
    assert "PermissionsBoundary" not in iam.writes[0][1]
    assert "put_role_permissions_boundary" not in _names(iam)
    spec = AgentSpec(**SPEC)
    assert agent_iam.verify_workshop_role(iam, enrolled, spec, _ctx(), "stable-id") == arn
    iam.role["PermissionsBoundary"] = _boundary(BOUNDARY)
    with pytest.raises(AppError):
        agent_iam.verify_workshop_role(iam, enrolled, spec, _ctx(), "stable-id")


def test_unset_boundary_refuses_an_existing_role_with_one(enrolled):
    iam = RecordingInventory()
    _existing(iam, enrolled, AgentSpec(**SPEC), boundary=BOUNDARY)
    with pytest.raises(AppError):
        _provision(iam, enrolled)
    assert _names(iam) == ["create_role"]


@pytest.mark.parametrize(
    "arn",
    [BOUNDARY, "arn:aws:iam::aws:policy/PowerUserAccess",
     f"arn:aws:iam::{CONFIG.account_id}:policy/team/a/launchpad-permissions-boundary"],
)
def test_boundary_is_set_on_a_new_role(enrolled, lab_env, arn):
    lab_env.refund_workshop = DATA | {"agent_role_boundary_arn": arn}
    iam = RecordingInventory()
    _, pins = _provision(iam, enrolled)
    assert iam.writes[0][1]["PermissionsBoundary"] == arn
    assert pins == ["stable-id"]
    assert "put_role_permissions_boundary" not in _names(iam)


def test_boundary_is_added_to_an_existing_role_without_one(enrolled, lab_env):
    lab_env.refund_workshop = DATA | {"agent_role_boundary_arn": BOUNDARY}
    iam = RecordingInventory()
    _existing(iam, enrolled, AgentSpec(**SPEC))
    _, pins = _provision(iam, enrolled)
    put = [kw for name, kw in iam.writes if name == "put_role_permissions_boundary"]
    assert put == [{"RoleName": agent_iam.role_name_for(enrolled.name, enrolled.id),
                    "PermissionsBoundary": BOUNDARY}]
    assert pins == ["stable-id"]


def test_boundary_already_present_is_kept(enrolled, lab_env):
    lab_env.refund_workshop = DATA | {"agent_role_boundary_arn": BOUNDARY}
    iam = RecordingInventory()
    _existing(iam, enrolled, AgentSpec(**SPEC), boundary=BOUNDARY)
    _, pins = _provision(iam, enrolled)
    assert "put_role_permissions_boundary" not in _names(iam)
    assert pins == ["stable-id"]


def test_existing_role_with_a_different_boundary_is_refused(enrolled, lab_env):
    lab_env.refund_workshop = DATA | {"agent_role_boundary_arn": BOUNDARY}
    iam = RecordingInventory()
    other = f"arn:aws:iam::{CONFIG.account_id}:policy/other-boundary"
    _existing(iam, enrolled, AgentSpec(**SPEC), boundary=other)
    with pytest.raises(AppError):
        _provision(iam, enrolled)
    assert _names(iam) == ["create_role"]
    assert iam.role["PermissionsBoundary"]["PermissionsBoundaryArn"] == other


def test_verify_accepts_only_the_configured_boundary(enrolled, lab_env):
    lab_env.refund_workshop = DATA | {"agent_role_boundary_arn": BOUNDARY}
    iam = RecordingInventory()
    spec = AgentSpec(**SPEC)
    _existing(iam, enrolled, spec, boundary=BOUNDARY)
    assert agent_iam.verify_workshop_role(iam, enrolled, spec, _ctx(), "stable-id")
    for actual in (None, f"arn:aws:iam::{CONFIG.account_id}:policy/other", "aws"):
        if actual is None:
            iam.role.pop("PermissionsBoundary")
        else:
            iam.role["PermissionsBoundary"] = _boundary(actual)
        with pytest.raises(AppError):
            agent_iam.verify_workshop_role(iam, enrolled, spec, _ctx(), "stable-id")
    assert iam.writes == []


@pytest.mark.parametrize(
    "arn",
    [
        "launchpad-permissions-boundary",
        f"arn:aws-cn:iam::{CONFIG.account_id}:policy/launchpad-permissions-boundary",
        f"arn:aws:iam::{'2' * 12}:policy/launchpad-permissions-boundary",
        f"arn:aws:iam::{CONFIG.account_id}:role/launchpad-permissions-boundary",
        f"arn:aws:s3:::{CONFIG.account_id}:policy/launchpad-permissions-boundary",
        f"arn:aws:iam:us-west-2:{CONFIG.account_id}:policy/launchpad-permissions-boundary",
        f"arn:aws:iam::{CONFIG.account_id}:policy/",
        f"arn:aws:iam::{CONFIG.account_id}:policy/a//b",
        f"arn:aws:iam::{CONFIG.account_id}:policy/bad name",
        f"arn:aws:iam::{CONFIG.account_id}:policy/launchpad-permissions-boundary\n",
        f" {BOUNDARY}",
    ],
)
def test_invalid_boundary_fails_before_any_write(enrolled, lab_env, arn):
    lab_env.refund_workshop = DATA | {"agent_role_boundary_arn": arn}
    iam = RecordingInventory()
    with pytest.raises(AppError) as raised:
        _provision(iam, enrolled)
    assert "agent_role_boundary_arn" in raised.value.message
    assert iam.writes == []
    # also refused at save and deploy time, which call `bound` before any Runtime write
    with pytest.raises(AppError) as raised:
        lab.bound(AgentSpec(**SPEC), CONFIG.account_id, CONFIG.region, CONFIG.project_id)
    assert "agent_role_boundary_arn" in raised.value.message


def test_boundary_is_an_optional_string_binding():
    assert lab.Lab(**DATA).agent_role_boundary_arn == ""
    assert lab.Lab(**DATA, agent_role_boundary_arn=BOUNDARY).agent_role_boundary_arn == BOUNDARY
    # the instructor's serve.py passes the dumped binding to a `dict[str, str]` setting
    assert all(isinstance(v, str) for v in json.loads(lab.Lab(**DATA).model_dump_json()).values())
# The lab runs in exactly these two Regions. Every ARN the binding builds or checks
# names the lab's own Region, so a source or target from the other one never passes.
REGIONS = ("us-east-1", "us-west-2")


def other_region(region: str) -> str:
    return next(r for r in REGIONS if r != region)


@pytest.mark.parametrize("region", REGIONS)
def test_binding_accepts_each_supported_region(region):
    bound = lab.Lab(**(DATA | {"region": region}))
    assert bound.region == region
    assert bound.kb == f"arn:aws:bedrock:{region}:{DATA['account_id']}:knowledge-base/" + "K" * 10
    assert bound.base == f"arn:aws:bedrock-agentcore:{region}:{DATA['account_id']}"


@pytest.mark.parametrize(
    "region",
    ["us-east-2", "us-west-1", "eu-west-1", "US-EAST-1", "us-east-1 ", "us-east-1\n", "", "*"],
)
def test_binding_rejects_other_regions(region):
    with pytest.raises(ValidationError):
        lab.Lab(**(DATA | {"region": region}))


@pytest.fixture(params=REGIONS)
def regional(request, monkeypatch):
    data = DATA | {"region": request.param}
    config = lab.Lab(**data)
    s = SimpleNamespace(
        run_mode="dev",
        per_agent_execution_roles=True,
        refund_workshop=data,
        account_id=config.account_id,
        region=config.region,
    )
    monkeypatch.setattr(lab, "get_settings", lambda: s)
    with SessionLocal() as db:
        ws = db.get(Workspace, "default")
        ws.resources = {"artifacts_bucket": config.bucket}
        ws.account_id = config.account_id
        ws.region = config.region
        db.add(Project(id=config.project_id, name=config.project_id))
        db.add(ProjectWorkspace(project_id=config.project_id, workspace_id="default"))
        db.commit()
    with project_context(config.project_id):
        yield config


def regional_spec(config, region=None):
    region = region or config.region
    kb = f"arn:aws:bedrock:{region}:{config.account_id}:knowledge-base/{config.knowledge_base_id}"
    spec = json.loads(json.dumps(SPEC))
    spec["agent_context"]["sources"] = [{"kind": "knowledge_base", "arn": kb}]
    return AgentSpec(**spec)


def test_regional_binding_uses_only_its_own_region(regional):
    region, account, project = regional.region, regional.account_id, regional.project_id
    assert lab.bound(regional_spec(regional), account, region, project) == regional
    # A source from the other Region is a different knowledge base.
    with pytest.raises(AppError) as mismatch:
        lab.bound(regional_spec(regional, other_region(region)), account, region, project)
    assert mismatch.value.code == "agent.workshop_mismatch"
    # A workspace in the other Region does not see this lab at all.
    with pytest.raises(AppError) as disabled:
        lab.bound(regional_spec(regional), account, other_region(region), project)
    assert disabled.value.code == "agent.workshop_disabled"
    ctx = agent_iam.RoleContext(
        account_id=account, region=region, artifacts_bucket=regional.bucket, ecr_repo_arn=""
    )
    doc = agent_iam.policy_document(regional_spec(regional), ctx)
    grants = {s["Sid"]: s for s in doc["Statement"]}
    assert grants["AgentContextMcp"]["Condition"]["StringEquals"]["aws:RequestedRegion"] == region
    assert grants["WorkshopRefund"]["Resource"] == [
        f"arn:aws:bedrock-agentcore:{region}:{account}:gateway/{regional.gateway_id}"
    ]
    assert grants["AgentContextKb"]["Resource"] == [regional.kb]
    assert other_region(region) not in json.dumps(doc)
    env = lab.runtime_env(regional_spec(regional), "default", {"artifacts_bucket": regional.bucket})
    assert env["RW_ENGINE_ARN"] == (
        f"arn:aws:bedrock-agentcore:{region}:{account}:policy-engine/{regional.engine_id}"
    )


@pytest.mark.parametrize(
    "drift", ["source", "gateway", "engine", "function", None], ids=lambda d: d or "same-region"
)
def test_regional_binding_refuses_arns_from_the_other_region(regional, monkeypatch, drift):
    region, account = regional.region, regional.account_id

    def arn(service, kind, value):
        where = other_region(region) if drift == kind else region
        return f"arn:aws:{service}:{where}:{account}:{value}"

    ws = WorkspaceContext(account, region, {"artifacts_bucket": regional.bucket}, id="default")
    context = {"connectionMappings": [{"connectionId": regional.connection_id}]}
    monkeypatch.setattr(aws_context, "active_detail", lambda *_: context)
    source = arn("bedrock", "source", "knowledge-base/" + regional.knowledge_base_id)
    monkeypatch.setattr(
        aws_context, "resolve_sources", lambda *_: ([{"kind": "knowledge_base", "arn": source}], [])
    )
    gw = dict(
        status="READY",
        authorizerType="AWS_IAM",
        gatewayArn=arn("bedrock-agentcore", "gateway", "gateway/" + regional.gateway_id),
        protocolType="MCP",
        policyEngineConfiguration={
            "arn": arn("bedrock-agentcore", "engine", "policy-engine/" + regional.engine_id)
        },
    )
    fn = {
        "lambdaArn": arn("lambda", "function", f"function:{regional.prefix}-tool"),
        "toolSchema": {
            "inlinePayload": [
                {
                    "name": "refund",
                    "inputSchema": {
                        "properties": {
                            "amount_fen": {"type": "integer"},
                            "order_id": {"type": "string"},
                        },
                        "required": ["amount_fen", "order_id"],
                    },
                }
            ]
        },
    }
    ctl = SimpleNamespace(
        get_gateway=lambda **kw: gw,
        list_gateway_targets=lambda **kw: {"items": [{"targetId": "one"}]},
        get_gateway_target=lambda **kw: {
            "name": "shop",
            "status": "READY",
            "targetConfiguration": {"mcp": {"lambda": fn}},
        },
    )
    monkeypatch.setattr(client, "control_client", lambda _: ctl)
    if drift is None:
        lab.validate_binding(regional_spec(regional), ws)
    else:
        with pytest.raises(AppError):
            lab.validate_binding(regional_spec(regional), ws)


def _lab_reads(monkeypatch, config, mappings):
    """Every read-back `validate_binding` makes matches the lab, except the mappings."""
    monkeypatch.setattr(aws_context, "active_detail", lambda *_: {"connectionMappings": mappings})
    monkeypatch.setattr(
        aws_context,
        "resolve_sources",
        lambda *_: ([{"kind": "knowledge_base", "arn": config.kb}], []),
    )
    schema = {
        "properties": {"amount_fen": {"type": "integer"}, "order_id": {"type": "string"}},
        "required": ["amount_fen", "order_id"],
    }
    fn = {
        "lambdaArn": (
            f"arn:aws:lambda:{config.region}:{config.account_id}:function:{config.prefix}-tool"
        ),
        "toolSchema": {"inlinePayload": [{"name": "refund", "inputSchema": schema}]},
    }
    ctl = SimpleNamespace(
        get_gateway=lambda **kw: dict(
            status="READY",
            authorizerType="AWS_IAM",
            gatewayArn=config.base + ":gateway/" + config.gateway_id,
            protocolType="MCP",
            policyEngineConfiguration={"arn": config.base + ":policy-engine/" + config.engine_id},
        ),
        list_gateway_targets=lambda **kw: {"items": [{"targetId": "one"}]},
        get_gateway_target=lambda **kw: {
            "name": "shop",
            "status": "READY",
            "targetConfiguration": {"mcp": {"lambda": fn}},
        },
    )
    monkeypatch.setattr(client, "control_client", lambda _: ctl)
    return WorkspaceContext(
        config.account_id, config.region, {"artifacts_bucket": config.bucket}, id="default"
    )


def _connection_arn(config, **parts):
    """The ARN AWS Context reads back for a mapped connection, with `parts` replaced."""
    p = {
        "partition": "aws",
        "service": "context",
        "region": config.region,
        "account": config.account_id,
        "kind": "connection",
        "id": config.connection_id,
    } | parts
    return f"arn:{p['partition']}:{p['service']}:{p['region']}:{p['account']}:{p['kind']}/{p['id']}"


# GetAgentContext reads `connectionMappings[].connectionId` back as the full connection
# ARN even when the mapping was created with the bare ID; both name the lab's connection.
@pytest.mark.parametrize("form", ["id", "arn"])
def test_binding_accepts_the_lab_connection_as_id_or_arn(regional, monkeypatch, form):
    value = regional.connection_id if form == "id" else _connection_arn(regional)
    ws = _lab_reads(monkeypatch, regional, [{"connectionId": value}])
    lab.validate_binding(regional_spec(regional), ws)
    assert lab.connection_id(regional, value) == regional.connection_id


@pytest.mark.parametrize(
    "parts",
    [
        {"account": "2" * 12},
        {"region": "other"},
        {"region": ""},
        {"partition": "aws-cn"},
        {"partition": "aws-us-gov"},
        {"service": "bedrock-agentcore"},
        {"service": "contexts"},
        {"kind": "agent-context"},
        {"kind": "connections"},
        {"id": "conn-other"},
        {"id": "conn-synthetic/extra"},
        {"id": "conn_synthetic"},
        {"id": "cn"},
        {"id": ""},
        {"id": "x" * 129},
    ],
    ids=lambda p: "-".join(f"{k}={v[:16]}" for k, v in p.items()),
)
def test_binding_refuses_a_connection_arn_that_is_not_the_lab_one(regional, monkeypatch, parts):
    if parts.get("region") == "other":
        parts = {"region": other_region(regional.region)}
    value = _connection_arn(regional, **parts)
    ws = _lab_reads(monkeypatch, regional, [{"connectionId": value}])
    with pytest.raises(AppError) as mismatch:
        lab.validate_binding(regional_spec(regional), ws)
    assert mismatch.value.code == "agent.workshop_mismatch"
    assert lab.connection_id(regional, value) != regional.connection_id


@pytest.mark.parametrize(
    "value",
    [
        "conn-other",
        "conn-synthetic ",
        " conn-synthetic",
        "CONN-SYNTHETIC",
        "conn_synthetic",
        "x/conn-synthetic",
        "connection/conn-synthetic",
        "",
        None,
        123,
        "{arn} ",
        "{arn}/",
        "{arn}\n",
        "x{arn}",
        "{arn}:extra",
        "arn:aws:context:{region}:{account}::connection/conn-synthetic",
        "arn:aws:context:{region}:{account}:connection:conn-synthetic",
        "arn:aws:context:{region}:{account}:connection/x/conn-synthetic",
        "arn:aws:context:{region}::connection/conn-synthetic",
        "arn:aws:context:{region}:{account}0:connection/conn-synthetic",
        "arn:aws:context:{region}:{account}:connection/",
    ],
)
def test_binding_refuses_other_connection_values(regional, monkeypatch, value):
    if isinstance(value, str):
        value = value.format(
            arn=_connection_arn(regional), region=regional.region, account=regional.account_id
        )
    ws = _lab_reads(monkeypatch, regional, [{"connectionId": value}])
    with pytest.raises(AppError):
        lab.validate_binding(regional_spec(regional), ws)


@pytest.mark.parametrize(
    "mappings",
    [
        [],
        [{}],
        [{"connectionId": None}],
        ["id", "id"],
        ["id", "arn"],
        ["arn", "arn"],
        ["arn", "other"],
        ["other", "arn"],
    ],
    ids=lambda m: "+".join(x if isinstance(x, str) else "mapping" for x in m) or "none",
)
def test_binding_requires_exactly_the_one_lab_connection(regional, monkeypatch, mappings):
    forms = {
        "id": regional.connection_id,
        "arn": _connection_arn(regional),
        "other": _connection_arn(regional, id="conn-other"),
    }
    mappings = [{"connectionId": forms[m]} if isinstance(m, str) else m for m in mappings]
    ws = _lab_reads(monkeypatch, regional, mappings)
    with pytest.raises(AppError):
        lab.validate_binding(regional_spec(regional), ws)


@pytest.mark.parametrize(
    "value", ["arn:aws:context:us-west-2:" + "1" * 12 + ":connection/conn-synthetic", "conn/x", ""]
)
def test_lab_connection_binding_still_takes_only_a_bare_id(value):
    with pytest.raises(ValidationError):
        lab.Lab(**(DATA | {"connection_id": value}))
