"""An agent bound to an AWS Context Agent Context (ADR 0003) — hermetic.

Each creation method wires it the way AWS's guide wires its framework
(docs.aws.amazon.com/context/latest/userguide/sdks-and-frameworks.html): a Harness
mounts AWS Context's MCP server as a SigV4 ``remote_mcp`` tool, a Strands runtime opens
an in-process ``aws_iam_streamablehttp_client``, and a Claude Agent SDK container runs
the pinned ``mcp-proxy-for-aws-cli`` stdio proxy. IAM grants exactly the opened tools
on that one Agent Context.
"""

import sys
import types
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.session import Session as BotoSession
from botocore.validate import validate_parameters
from pydantic import ValidationError

from app.core.db import SessionLocal
from app.deployer import harness as harness_deployer
from app.deployer.zip_runtime import platform_requirements
from app.models.ledger import Agent
from app.routers import agents as agents_router
from app.schemas.agent import AgentSpec
from app.services import agent_iam, aws_context, invoke, project_iam
from app.services.agentcore import harness as hc
from app.templates import agent_context_support as support
from app.templates import claude_sdk_agent, strands_agent
from tests.conftest import client_error, ws_ctx

AC = "ac-ffe7d5132756480e9cd58ac3e1b0d6b2"
REF = {"agent_context_id": AC, "name": "anycompany-hr"}
ALL_TOOLS = ["AgenticRetrieveStream", "SearchAgentContext", "TraverseAgentContext", "ExecuteSql"]
CONTROL = BotoSession().get_service_model("bedrock-agentcore-control")


def spec(method="harness", **extra) -> AgentSpec:
    body = {"name": "hr-agent", "method": method, "system_prompt": "Help HR.",
            "agent_context": REF, **extra}
    return AgentSpec(**body)


# ── the spec ─────────────────────────────────────────────────────────────────


def test_defaults_to_agentic_retrieval_and_orders_the_tools():
    assert spec().agent_context.tools == ["AgenticRetrieveStream"]
    picked = spec(agent_context={**REF, "tools": ["ExecuteSql", "AgenticRetrieveStream",
                                                   "ExecuteSql"]})
    assert picked.agent_context.tools == ["AgenticRetrieveStream", "ExecuteSql"]
    assert "agent_context" not in AgentSpec(name="hr-agent", method="harness",
                                            system_prompt="x").model_dump()


@pytest.mark.parametrize("bad", [
    {"agent_context_id": "AC_Upper"},
    {"agent_context_id": AC, "tools": []},
    {"agent_context_id": AC, "tools": ["CreateChangeSet"]},
    {"agent_context_id": AC, "extra": 1},
])
def test_refuses_a_malformed_ref(bad):
    with pytest.raises(ValidationError):
        spec(agent_context=bad)


@pytest.mark.parametrize(("method", "extra"), [
    ("studio", {}),
    ("byoc", {"byoc": {"artifact_kind": "code_zip", "upload_id": "u1"}}),
    ("zip_runtime", {"protocol": "a2a"}),
    ("harness", {"context_layer": {"namespace_id": "11111111-2222-3333-4444-555555555555"}}),
    ("harness", {"tools": [{"type": "mcp", "name": "aws_context",
                            "config": {"url": "https://x.example/mcp"}}]}),
])
def test_refuses_where_it_cannot_be_wired(method, extra):
    with pytest.raises(ValidationError, match="agent_context.unsupported|context_layer"):
        spec(method, **extra)


@pytest.mark.parametrize("method", ["harness", "zip_runtime", "container"])
def test_binds_on_the_three_methods(method):
    assert spec(method).agent_context.agent_context_id == AC


# ── IAM ──────────────────────────────────────────────────────────────────────

ROLE = agent_iam.RoleContext(
    account_id="111122223333", region="us-west-2", artifacts_bucket="b",
    ecr_repo_arn="arn:aws:ecr:us-west-2:1:repository/r")


def _statements(document, sid):
    return [s for s in document["Statement"] if s.get("Sid") == sid]


SOURCES = [
    {"kind": "knowledge_base",
     "arn": "arn:aws:bedrock:us-west-2:111122223333:knowledge-base/KB123"},
    {"kind": "glue_database", "arn": "arn:aws:glue:us-west-2:111122223333:database/anyhr",
     "s3_locations": ["s3://hr-data/anyhr/employees/", "s3://hr-data/anyhr/departments/"]},
]


def test_role_grants_every_read_action_on_that_agent_context():
    # agentic retrieval runs search/traverse/SQL as the caller (live 2026-12-05), so
    # IAM carries them all; the opened tools only decide what the model can call
    doc = agent_iam.policy_document(spec(), ROLE)
    (read,) = _statements(doc, "AgentContextRead")
    assert read["Action"] == [f"context:{t}" for t in ALL_TOOLS]
    assert read["Resource"] == [f"arn:aws:context:us-west-2:111122223333:agent-context/{AC}"]
    assert _statements(doc, "AgentContextMcp")[0]["Action"] == ["context-mcp:InvokeMcp"]
    assert not _statements(doc, "AgentContextKb")  # no resolved sources → no source grant
    plain = agent_iam.policy_document(
        AgentSpec(name="hr-agent", method="harness", system_prompt="x"), ROLE)
    assert not _statements(plain, "AgentContextRead")


def test_role_reads_exactly_the_resolved_sources():
    doc = agent_iam.policy_document(spec(agent_context={**REF, "sources": SOURCES}), ROLE)
    assert _statements(doc, "AgentContextKb")[0]["Resource"] == [SOURCES[0]["arn"]]
    assert _statements(doc, "AgentContextKb")[0]["Action"] == [
        "bedrock:Retrieve", "bedrock:GetDocumentContent"]
    assert _statements(doc, "AgentContextGlue")[0]["Resource"] == [
        "arn:aws:glue:us-west-2:111122223333:catalog",
        "arn:aws:glue:us-west-2:111122223333:database/anyhr",
        "arn:aws:glue:us-west-2:111122223333:table/anyhr/*",
    ]
    assert _statements(doc, "AgentContextS3Read")[0]["Resource"] == [
        "arn:aws:s3:::hr-data/anyhr/employees/*", "arn:aws:s3:::hr-data/anyhr/departments/*"]
    assert _statements(doc, "AgentContextS3List")[0]["Resource"] == ["arn:aws:s3:::hr-data"]


def test_sources_are_server_owned_and_kept_out_of_an_empty_dump():
    dumped = spec().model_dump()["agent_context"]
    assert "sources" not in dumped and "skipped" not in dumped
    with pytest.raises(ValidationError):
        spec(agent_context={**REF, "sources": [{"kind": "s3", "arn": "arn:aws:s3:::x"}]})


def test_an_isolated_project_boundary_allows_the_read_actions():
    inp = project_iam.BoundaryInputs(project_id="p1", account_id="111122223333",
                                     region="us-west-2")
    doc = project_iam.boundary_policy_document(inp)
    (stmt,) = _statements(doc, "AgentContext")
    assert set(stmt["Action"]) == {f"context:{t}" for t in ALL_TOOLS}
    assert stmt["Resource"] == ["arn:aws:context:us-west-2:111122223333:agent-context/*"]
    grants = support.source_grants(spec(agent_context={**REF, "sources": SOURCES}))
    inp = project_iam.BoundaryInputs(
        project_id="p1", account_id="111122223333", region="us-west-2",
        agent_context_grants=tuple((k, tuple(v)) for k, v in grants.items() if v))
    doc = project_iam.boundary_policy_document(inp)
    assert _statements(doc, "AcSrcKb")[0]["Resource"] == [SOURCES[0]["arn"]]
    assert _statements(doc, "AcSrcS3Read")[0]["Resource"] == grants["s3_objects"]


# ── Harness ──────────────────────────────────────────────────────────────────


def _harness_params(s: AgentSpec, **kwargs):
    return harness_deployer.build_create_params(
        s, "arn:aws:iam::111122223333:role/r", None, region="us-west-2", **kwargs)


def test_harness_mounts_a_sigv4_remote_mcp_tool_and_allows_only_the_opened_tools():
    params = _harness_params(spec(agent_context={**REF, "tools": ["AgenticRetrieveStream",
                                                                  "SearchAgentContext"]}))
    (tool,) = [t for t in params["tools"] if t["name"] == support.SERVER_NAME]
    assert tool == {
        "type": "remote_mcp", "name": "aws_context",
        "config": {"remoteMcp": {
            "url": "https://context-mcp.us-west-2.api.aws/mcp",
            "outboundAuth": {"awsIam": {"service": "context-mcp", "region": "us-west-2"}},
        }},
    }
    assert "@aws_context" not in params["allowedTools"]
    assert {"@aws_context/aws_context_context___AgenticRetrieveStream",
            "@aws_context/aws_context_context___SearchAgentContext"} <= set(params["allowedTools"])
    assert all(len(p) <= 64 for p in params["allowedTools"])
    validate_parameters(params, CONTROL.operation_model("CreateHarness").input_shape)
    prompt = params["systemPrompt"][0]["text"]
    assert f"agentContextId `{AC}`" in prompt
    assert "`aws_context_context___AgenticRetrieveStream`" in prompt


def test_harness_explicit_allowed_tools_keep_the_agent_context():
    params = _harness_params(spec(allowed_tools=["@builtin"]))
    assert params["allowedTools"] == [
        "@builtin", "@aws_context/aws_context_context___AgenticRetrieveStream"]


def test_harness_needs_the_region_and_strips_its_addendum_back():
    with pytest.raises(ValueError, match="region"):
        harness_deployer.build_create_params(spec(), "arn:r", None)
    s = spec()
    deployed = _harness_params(s)["systemPrompt"][0]["text"]
    assert harness_deployer.strip_generated_prompt(s, deployed) == "Help HR."


def test_a_user_token_turn_keeps_the_deployed_agent_context_tool(monkeypatch):
    deployed = _harness_params(spec())
    monkeypatch.setattr(hc, "get_harness", lambda client, hid: {
        "tools": deployed["tools"], "allowedTools": deployed["allowedTools"]})
    monkeypatch.setattr(invoke, "control_client", lambda ws: object())
    agent = SimpleNamespace(spec=spec().model_dump(), resource_id="h-1")
    overrides = invoke.harness_user_overrides(agent, ws_ctx(), "user-jwt")
    assert any(t["name"] == "aws_context" for t in overrides["tools"])
    assert "@aws_context/aws_context_context___AgenticRetrieveStream" in overrides["allowedTools"]


# ── Strands ──────────────────────────────────────────────────────────────────


def test_strands_renders_the_mcp_client_only_for_a_bound_spec():
    source = strands_agent.render_main_py(spec("zip_runtime"))
    compile(source, "main.py", "exec")
    assert "AGENT_CONTEXT = {'agent_context_id': '" + AC in source
    assert "+ agent_context_tools(stack)" in source
    assert "aws_iam_streamablehttp_client" in source
    plain = strands_agent.render_main_py(
        AgentSpec(name="hr-agent", method="zip_runtime", system_prompt="Help HR."))
    assert "AGENT_CONTEXT" not in plain and "__LAUNCHPAD_AGENT_CONTEXT" not in plain


def test_strands_requirements_add_the_pinned_proxy_client():
    bound = platform_requirements("zip_runtime", "bedrock", "http", agent_context=True)
    assert support.STRANDS_REQUIREMENT in bound
    assert support.STRANDS_REQUIREMENT not in platform_requirements("zip_runtime", "bedrock")


def _strands_block(monkeypatch, tools, *, region="us-west-2"):
    """Run the rendered block against fake mcp_proxy_for_aws / strands MCP modules."""
    seen = {}

    class FakeClient:
        def __init__(self, factory):
            seen["factory"] = factory

        def start(self):
            seen["started"] = True

        def stop(self, *args):
            seen["stopped"] = True

        def list_tools_sync(self):
            return [SimpleNamespace(tool_name=name) for name in tools]

    proxy = types.ModuleType("mcp_proxy_for_aws.client")
    proxy.aws_iam_streamablehttp_client = lambda **kw: seen.setdefault("kwargs", kw)
    monkeypatch.setitem(sys.modules, "mcp_proxy_for_aws", types.ModuleType("mcp_proxy_for_aws"))
    monkeypatch.setitem(sys.modules, "mcp_proxy_for_aws.client", proxy)
    strands_mcp = types.ModuleType("strands.tools.mcp")
    strands_mcp.MCPClient = FakeClient
    monkeypatch.setitem(sys.modules, "strands.tools.mcp", strands_mcp)
    if region:
        monkeypatch.setenv("AWS_REGION", region)
    else:
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    namespace: dict = {}
    exec(support.render_strands_source(spec("zip_runtime")), namespace)  # noqa: S102
    with ExitStack() as stack:
        loaded = namespace["agent_context_tools"](stack)
        if "factory" in seen:
            seen["factory"]()
    return loaded, seen


def test_strands_block_loads_only_the_opened_tools_and_signs_as_context_mcp(monkeypatch):
    loaded, seen = _strands_block(monkeypatch, [
        "context___AgenticRetrieveStream", "context___CreateChangeSet"])
    assert [t.tool_name for t in loaded] == ["context___AgenticRetrieveStream"]
    assert seen["kwargs"]["endpoint"] == "https://context-mcp.us-west-2.api.aws/mcp"
    assert seen["kwargs"]["aws_service"] == "context-mcp"
    assert seen["kwargs"]["sse_read_timeout"] >= 120
    assert seen["stopped"]


def test_strands_block_without_a_region_loads_nothing(monkeypatch):
    loaded, seen = _strands_block(monkeypatch, ["context___AgenticRetrieveStream"], region="")
    assert loaded == [] and "factory" not in seen


# ── Claude Agent SDK container ───────────────────────────────────────────────


def test_container_runs_the_pinned_stdio_proxy_with_the_runtime_credentials(monkeypatch):
    source = claude_sdk_agent.render_main_py(spec("container"))
    compile(source, "main.py", "exec")
    assert "'mcp__aws_context__context___AgenticRetrieveStream'" in source
    assert "mcp_servers.update(_agent_context_mcp_servers())" in source
    start = source.index("def _agent_context_mcp_servers")
    end = source.index("def build_options")
    namespace: dict = {}
    exec("import os\nfrom typing import Any\n" + source[start:end], namespace)  # noqa: S102
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://169.254.170.2/creds")
    server = namespace["_agent_context_mcp_servers"]()["aws_context"]
    assert server["type"] == "stdio"
    assert server["command"] == support.CLI_COMMAND
    assert server["args"][:5] == ["https://context-mcp.us-west-2.api.aws/mcp", "--service",
                                  "context-mcp", "--region", "us-west-2"]
    assert server["env"]["AWS_CONTAINER_CREDENTIALS_FULL_URI"] == "http://169.254.170.2/creds"
    plain = claude_sdk_agent.render_main_py(
        AgentSpec(name="hr-agent", method="container", system_prompt="x"))
    assert "_agent_context_mcp_servers" not in plain and "__LAUNCHPAD_AGENT" not in plain


def test_container_image_installs_the_proxy_only_when_bound(tmp_path: Path):
    bound = claude_sdk_agent.assemble_build_context(spec("container"), tmp_path / "a")
    dockerfile = (bound / "Dockerfile").read_text()
    assert support.CLI_PACKAGE in dockerfile
    assert dockerfile.index(support.CLI_PACKAGE) < dockerfile.index("WORKDIR /app")
    plain = claude_sdk_agent.assemble_build_context(
        AgentSpec(name="hr-agent", method="container", system_prompt="x"), tmp_path / "b")
    assert (plain / "Dockerfile").read_text() == (
        Path(claude_sdk_agent.__file__).parent / "Dockerfile").read_text()


# ── the save path ────────────────────────────────────────────────────────────


class Control:
    def __init__(self, result, connections=None):
        self.result = result
        self.connections = connections or {}

    def get_agent_context(self, **params):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def get_connection(self, connectionId):
        found = self.connections.get(connectionId)
        if isinstance(found, Exception):
            raise found
        return found


class Glue:
    def __init__(self, tables):
        self.tables = tables

    def get_paginator(self, name):
        assert name == "get_tables"
        return SimpleNamespace(paginate=lambda DatabaseName: [{"TableList": self.tables}])


@pytest.fixture
def launched(monkeypatch):
    jobs: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda jid: jobs.append(jid))
    return jobs


def _aws(monkeypatch, result):
    monkeypatch.setattr(aws_context, "_client", lambda ctx, streaming=False: Control(result))


def _body(**extra):
    return {"name": "hr-agent", "method": "harness", "system_prompt": "Help HR.",
            "agent_context": {"agent_context_id": AC}, **extra}


def test_create_stores_the_agent_context_with_its_current_name(client, launched, monkeypatch):
    _aws(monkeypatch, {"id": AC, "name": "anycompany-hr", "status": "ACTIVE"})
    response = client.post("/api/agents", json=_body())
    assert response.status_code == 202, response.text
    assert response.json()["agent"]["spec"]["agent_context"] == {
        "agent_context_id": AC, "name": "anycompany-hr", "tools": ["AgenticRetrieveStream"]}
    assert len(launched) == 1


@pytest.mark.parametrize(("result", "code"), [
    (client_error("ResourceNotFoundException"), "agent_context.not_found"),
    ({"id": AC, "name": "x", "status": "CREATING"}, "agent_context.not_active"),
])
def test_create_refuses_a_missing_or_inactive_agent_context(client, launched, monkeypatch,
                                                             result, code):
    _aws(monkeypatch, result)
    response = client.post("/api/agents", json=_body())
    assert response.status_code == 422, response.text
    assert response.json()["code"] == code
    assert launched == []


def test_create_refuses_a_shared_execution_role():
    ctx = ws_ctx()
    with pytest.raises(Exception) as exc:
        aws_context.bind_agent_context(ctx, spec(), per_agent_roles=False)
    assert getattr(exc.value, "code", "") == "agent_context.shared_role"


def test_a_spec_without_one_passes_the_gate_untouched():
    plain = AgentSpec(name="hr-agent", method="harness", system_prompt="x")
    assert aws_context.bind_agent_context(ws_ctx(), plain, per_agent_roles=False) is plain


def test_detail_lists_the_bound_agents(client, monkeypatch):
    class Detail:
        def get_agent_context(self, **params):
            return {"id": AC, "name": "anycompany-hr", "status": "ACTIVE",
                    "connectionMappings": []}

    monkeypatch.setattr(aws_context, "_client", lambda ctx, streaming=False: Detail())
    with SessionLocal() as db:
        db.add(Agent(workspace_id="default", name="hr-bound", method="harness",
                     spec=spec(agent_context={**REF, "tools": ALL_TOOLS}).model_dump(),
                     status="active"))
        db.add(Agent(workspace_id="default", name="hr-other", method="harness",
                     spec=AgentSpec(name="hr-other", method="harness",
                                    system_prompt="x").model_dump(), status="active"))
        db.commit()
    res = client.get(f"/api/aws-context/{AC}")
    assert res.status_code == 200, res.text
    agents = res.json()["agent_context"]["agents"]
    assert [(a["name"], a["tools"]) for a in agents] == [("hr-bound", ALL_TOOLS)]


def test_save_resolves_the_sources_the_agent_must_read(monkeypatch):
    detail = {"id": AC, "name": "anycompany-hr", "status": "ACTIVE", "connectionMappings": [
        {"connectionId": "arn:conn/glue", "type": "GLUE_DATA_CATALOG",
         "pathSegments": [{"level": "glueDatabase", "id": "anyhr"}]},
        {"connectionId": "arn:conn/kb", "type": "BEDROCK_KNOWLEDGE_BASE"},
        {"connectionId": "arn:conn/roled", "type": "BEDROCK_KNOWLEDGE_BASE"},
        {"connectionId": "arn:conn/snow", "type": "SNOWFLAKE"},
        {"connectionId": "arn:conn/gone", "type": "GLUE_DATA_CATALOG"},
    ]}
    kb_arn = "arn:aws:bedrock:us-west-2:111122223333:knowledge-base/KB123"
    connections = {
        "arn:conn/glue": {"name": "anyhr-glue", "dataSource": {
            "type": "GLUE_DATA_CATALOG",
            "location": {"arn": "arn:aws:glue:us-west-2:111122223333:catalog"}}},
        "arn:conn/kb": {"name": "handbook", "dataSource": {
            "type": "BEDROCK_KNOWLEDGE_BASE", "location": {"arn": kb_arn}}},
        "arn:conn/roled": {"name": "roled", "accessConfig": {"iamRole": {"roleArn": "arn:r"}},
                           "dataSource": {"type": "BEDROCK_KNOWLEDGE_BASE",
                                          "location": {"arn": kb_arn + "X"}}},
        "arn:conn/snow": {"name": "snow", "dataSource": {
            "type": "SNOWFLAKE", "location": {"arn": "arn:aws:x"}}},
        "arn:conn/gone": client_error("ResourceNotFoundException"),
    }
    tables = [
        {"Name": "employees", "StorageDescriptor": {"Location": "s3://hr-data/anyhr/employees"}},
        {"Name": "departments",
         "StorageDescriptor": {"Location": "s3://hr-data/anyhr/departments/"}},
        {"Name": "payroll", "IsRegisteredWithLakeFormation": True},
    ]
    monkeypatch.setattr(aws_context, "_client",
                        lambda ctx, streaming=False: Control(detail, connections))
    ctx = ws_ctx()
    monkeypatch.setattr(type(ctx), "client", lambda self, service, *a, **k: Glue(tables))
    bound = aws_context.bind_agent_context(ctx, spec(), per_agent_roles=True).agent_context
    assert [s.model_dump() for s in bound.sources] == [
        {"kind": "glue_database", "arn": "arn:aws:glue:us-west-2:111122223333:database/anyhr",
         "s3_locations": ["s3://hr-data/anyhr/employees/", "s3://hr-data/anyhr/departments/"]},
        {"kind": "knowledge_base", "arn": kb_arn, "s3_locations": []},
    ]
    notes = " | ".join(bound.skipped)
    assert "1 Lake Formation table" in notes
    assert "roled: read by its data access role" in notes
    assert "snow: SNOWFLAKE" in notes
    assert "connection unreadable" in notes
    # a client-sent source never survives the save
    forged = spec(agent_context={**REF, "sources": [{"kind": "knowledge_base",
                                                       "arn": kb_arn + "FORGED"}]})
    rebound = aws_context.bind_agent_context(ctx, forged, per_agent_roles=True).agent_context
    assert all("FORGED" not in s.arn for s in rebound.sources)



def test_a_connection_mapped_table_by_table_is_noted_once(monkeypatch):
    """Lab 5 spike: one Glue connection with a data access role, eight table mappings, and
    the gateway's access note said "…: read by its data access role" eight times."""
    tables = [f"arn:aws:glue:us-west-2:111122223333:table/anyretail/t{i}" for i in range(8)]
    detail = {"id": AC, "status": "ACTIVE", "connectionMappings": [
        *({"connectionId": "arn:conn/roled", "type": "GLUE_DATA_CATALOG",
           "pathSegments": [{"level": "glueTable", "id": arn}]} for arn in tables),
        {"connectionId": "arn:conn/other", "type": "GLUE_DATA_CATALOG"},
        {"connectionId": "arn:conn/gone", "type": "GLUE_DATA_CATALOG"},
        {"connectionId": "arn:conn/gone", "type": "GLUE_DATA_CATALOG"},
    ]}
    role = {"iamRole": {"roleArn": "arn:r"}}
    connections = {
        "arn:conn/roled": {"name": "anyretail-glue", "accessConfig": role,
                           "dataSource": {"type": "GLUE_DATA_CATALOG"}},
        "arn:conn/other": {"name": "other-glue", "accessConfig": role,
                           "dataSource": {"type": "GLUE_DATA_CATALOG"}},
        "arn:conn/gone": client_error("ResourceNotFoundException"),
    }
    monkeypatch.setattr(aws_context, "_client",
                        lambda ctx, streaming=False: Control(detail, connections))
    sources, skipped = aws_context.resolve_sources(ws_ctx(), detail, gateway=True)
    assert sources == []
    assert skipped == [
        "anyretail-glue: read by its data access role",
        "other-glue: read by its data access role",
        "gone: connection unreadable (ClientError)",
    ]


def test_a_gateway_saved_with_repeated_notes_shows_each_once():
    from app.services import context_gateway

    row = SimpleNamespace(revision=1, gateway_id="gw-1234567890", target_id="t", owner_key="k",
                          settings={"skipped": ["a: read by its data access role"] * 8
                                    + ["b: no Glue database in scope, no grant"]})
    assert context_gateway.summary(row, admin=True)["skipped"] == [
        "a: read by its data access role", "b: no Glue database in scope, no grant"]
    assert row.settings["skipped"].count("a: read by its data access role") == 8  # row untouched
