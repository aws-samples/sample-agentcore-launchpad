"""Phase-one Context Gateway governance, IAM and the three generated clients."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.session import Session as BotoSession
from botocore.validate import validate_parameters

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.models.ledger import Agent, AgentContextGateway
from app.services import agent_iam, aws_context
from app.services import context_gateway as cg
from app.services.agentcore import context_target as target
from app.templates import agent_context_support as support
from tests.conftest import client_error, ws_ctx
from tests.test_agent_context_binding import AC, ROLE, _harness_params, spec

GID = "example-0123456789"
TID = "1234567890"
URL = f"https://{GID}.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp"
OP = support.DEFAULT_TOOL
CONTROL = BotoSession().get_service_model("bedrock-agentcore-control")


def cmd(action, revision=0, **values):
    return cg.Change(action=action, revision=revision, **values)


@pytest.fixture
def cloud(monkeypatch):
    ws = ws_ctx()
    iam = Mock()
    control = Mock()
    monkeypatch.setattr(
        type(ws), "client", lambda self, service: iam if service == "iam" else control
    )
    monkeypatch.setattr(aws_context, "active_detail", lambda *args: {"name": "HR"})
    monkeypatch.setattr(aws_context, "resolve_sources", lambda *args, **kwargs: ([], []))
    state = {"targets": []}
    iam.get_role.side_effect = client_error("NoSuchEntity")

    def create_role(**args):
        iam.get_role.side_effect = None
        iam.get_role.return_value = {"Role": {"Tags": args["Tags"]}}

    iam.create_role.side_effect = create_role

    def create_gw(**args):
        validate_parameters(args, CONTROL.operation_model("CreateGateway").input_shape)
        state["gateway"] = {
            **args,
            "gatewayId": GID,
            "gatewayUrl": URL,
            "status": "READY",
            "gatewayArn": f"arn:aws:bedrock-agentcore:{ws.region}:{ws.account_id}:gateway/{GID}",
        }
        return state["gateway"]

    control.create_gateway.side_effect = create_gw
    control.get_gateway.side_effect = lambda **kw: state["gateway"]
    control.list_tags_for_resource.side_effect = lambda **kw: {"tags": state["gateway"]["tags"]}
    control.list_gateway_targets.side_effect = lambda **kw: {"items": state["targets"]}

    def create_target(**args):
        validate_parameters(
            args,
            CONTROL.operation_model(
                "UpdateGatewayTarget" if "targetId" in args else "CreateGatewayTarget"
            ).input_shape,
        )
        info = {
            **args,
            "targetId": TID,
            "gatewayArn": state["gateway"]["gatewayArn"],
            "status": "READY",
        }
        state["targets"] = [info]
        return info

    control.create_gateway_target.side_effect = create_target
    control.update_gateway_target.side_effect = create_target
    control.get_gateway_target.side_effect = lambda **kw: state["targets"][0]

    def discover(ws, url, service):
        if service == "context-mcp":
            return {
                "context___" + op: {
                    "inputSchema": {
                        "type": "object",
                        "properties": {},
                        "required": ["agentContextId"],
                    }
                }
                for op in support.GATEWAY_TOOLS
            }
        assert url == URL
        schema = state["targets"][0]["targetConfiguration"]["mcp"]["mcpServer"]["mcpToolSchema"]
        return {
            t["name"]: {**t, "name": "ac___" + t["name"]}
            for t in json.loads(schema["inlinePayload"])["tools"]
        }

    monkeypatch.setattr(target, "catalog", discover)
    return SimpleNamespace(ws=ws, control=control, iam=iam, state=state)


def test_managed_lifecycle_and_binding(cloud):
    ws = cloud.ws
    with SessionLocal() as db:
        created = cg.manage(db, ws, AC, cmd("create"))
        assert created["verified"] and created["visibility"] == "admins"
        assert created["tools"] == [OP]
        with pytest.raises(AppError):
            cg.bind(db, ws, spec(), per_agent_roles=True)
        acl = cg.manage(db, ws, AC, cmd("access", created["revision"], visibility="all"))
        with pytest.raises(AppError):
            cg.manage(db, ws, AC, cmd("disable", created["revision"]))
        with pytest.raises(AppError):
            cg.bind(
                db,
                ws,
                spec(agent_context={"agent_context_id": AC, "tools": ["ExecuteSql"]}),
                per_agent_roles=True,
            )
        bound = cg.bind(
            db,
            ws,
            spec(
                agent_context={
                    "agent_context_id": AC,
                    "gateway_id": "bad-1234567890",
                    "sources": [
                        {
                            "kind": "knowledge_base",
                            "arn": "arn:aws:bedrock:us-west-2:111122223333:knowledge-base/other",
                        }
                    ],
                }
            ),
            per_agent_roles=True,
        )
        assert bound.agent_context.gateway_id == GID and not bound.agent_context.sources
        assert support.mcp_tool_names(bound) == ["ac___context___AgenticRetrieveStream"]
        direct = cg.bind(db, ws, spec(), per_agent_roles=True, previous=spec().model_dump())
        assert not direct.agent_context.via
        migrated = cg.bind(
            db,
            ws,
            spec(agent_context={"agent_context_id": AC, "via": "gateway"}),
            per_agent_roles=True,
            previous=direct.model_dump(),
        )
        assert migrated == bound
        row = Agent(
            workspace_id=ws.id,
            name="hr",
            method="harness",
            status="active",
            spec=bound.model_dump(),
        )
        db.add(row)
        db.commit()
        with project_context("unrelated"), pytest.raises(AppError):
            cg.manage(db, ws, AC, cmd("delete", acl["revision"], confirm=AC))
        cloud.control.delete_gateway.assert_not_called()
        disabled = cg.manage(db, ws, AC, cmd("disable", acl["revision"]))
        assert disabled["disabled"]
        assert (
            json.loads(cloud.iam.put_role_policy.call_args.kwargs["PolicyDocument"])["Statement"][
                0
            ]["Effect"]
            == "Deny"
        )
        with pytest.raises(AppError):
            cg.check_invoke(row)
        enabled = cg.manage(db, ws, AC, cmd("enable", disabled["revision"]))
        cg.check_agent(db, row, ws)
        assert enabled["verified"]
        assert cloud.control.create_gateway.call_count == 1
        assert cloud.control.update_gateway_target.call_count == 1


def test_external_unlink_never_deletes(cloud):
    with SessionLocal() as db:
        cg.manage(db, cloud.ws, AC, cmd("create"))
        db.delete(cg.lookup(db, cloud.ws.id, AC))
        db.commit()
        linked = cg.manage(db, cloud.ws, AC, cmd("link", gateway_id=GID, target_id=TID))
        assert not linked["owned"]
        with pytest.raises(AppError):
            cg.manage(db, cloud.ws, AC, cmd("delete", linked["revision"], confirm=AC))
        cg.manage(db, cloud.ws, AC, cmd("unlink", linked["revision"]))
        cloud.control.delete_gateway_target.assert_not_called()
        cloud.iam.delete_role.assert_not_called()


def test_scoped_schema_is_mandatory(cloud):
    cfg = target.target_config(cloud.ws, AC, [OP])
    schema = cfg["targetConfiguration"]["mcp"]["mcpServer"]["mcpToolSchema"]
    tools = json.loads(schema["inlinePayload"])["tools"]
    for context, region, approved in [
        (AC, "us-east-1", [OP]),
        ("ac-another", "us-west-2", [OP]),
        (AC, "us-west-2", ["ExecuteSql"]),
    ]:
        with pytest.raises(AppError):
            target.validate_tools(tools, context, region, approved)
    with pytest.raises(AppError):
        target.target_config(cloud.ws, AC, ["PutTrace"])


@pytest.mark.parametrize("method", ["harness", "container", "zip_runtime"])
def test_gateway_clients_and_iam(method):
    s = spec(method, agent_context={"agent_context_id": AC, "via": "gateway", "gateway_id": GID})
    policy = agent_iam.policy_document(s, ROLE)
    statements = {i["Sid"]: i for i in policy["Statement"]}
    assert "AgentContextRead" not in statements and "AgentContextMcp" not in statements
    assert statements["AgentContextGateway"]["Resource"] == [
        f"arn:aws:bedrock-agentcore:us-west-2:111122223333:gateway/{GID}"
    ]
    if method == "harness":
        params = _harness_params(s)
        assert any("ac___context___AgenticRetrieveStream" in p for p in params["allowedTools"])
        mcp = params["tools"][-1]["config"]["remoteMcp"]
        assert mcp["url"] == URL and mcp["outboundAuth"]["awsIam"]["service"] == "bedrock-agentcore"
    else:
        code = (
            support.render_strands_source
            if method == "zip_runtime"
            else support.render_claude_source
        )(s)
        compile(code, "generated.py", "exec")
        assert GID in code and "bedrock-agentcore" in code


def test_user_required_blocks_playground_and_schema(client, monkeypatch):
    with SessionLocal() as db:
        db.add(
            AgentContextGateway(
                workspace_id="default",
                context_id=AC,
                settings={"visibility": "all", "projects": [], "require_user": True},
            )
        )
        db.commit()
    monkeypatch.setattr(aws_context, "stream", lambda *a, **kw: pytest.fail("retrieval"))
    for path, body in [("playground", {"query": "test"}), ("schema", {"connection_id": "conn"})]:
        res = client.post(f"/api/aws-context/{AC}/{path}", json=body)
        assert res.status_code == 403 and res.json()["code"] == "aws_context.user_required"


def test_create_on_existing_gateway_and_remove_only_owned_target(cloud):
    ws = cloud.ws
    gw = cloud.control
    cloud.state["gateway"] = {
        "gatewayArn": f"arn:aws:bedrock-agentcore:{ws.region}:{ws.account_id}:gateway/{GID}",
        "gatewayUrl": URL,
        "authorizerType": "AWS_IAM",
        "protocolType": "MCP",
        "status": "READY",
        "roleArn": "arn:aws:iam::111122223333:role/external",
    }
    with SessionLocal() as db:
        info = cg.manage(db, ws, AC, cmd("create", gateway_id=GID))
        assert info["verified"] and info["existing_gateway"]
        cloud.iam.put_role_policy.assert_not_called()
        gw.create_gateway.assert_not_called()
        with pytest.raises(AppError):
            cg.manage(db, ws, AC, cmd("delete", info["revision"], confirm="other"))

        def delete_target(**kwargs):
            cloud.state["targets"] = []
            gw.get_gateway_target.side_effect = client_error("ResourceNotFoundException")

        gw.delete_gateway_target.side_effect = delete_target
        cg.manage(db, ws, AC, cmd("delete", info["revision"], confirm=AC))
        gw.delete_gateway_target.assert_called_once_with(gatewayIdentifier=GID, targetId=TID)
        gw.delete_gateway.assert_not_called()
        cloud.iam.delete_role.assert_not_called()


def test_admin_route_and_project_access(client, cloud):
    path = f"/api/aws-context/{AC}"
    created = client.post(path + "/gateway", json={"action": "create", "revision": 0})
    assert created.status_code == 200, created.text
    settings = created.json()
    assert settings["visibility"] == "admins"
    assert client.post(path + "/gateway/test").status_code == 404
    published = client.post(
        path + "/gateway",
        json={"action": "access", "visibility": "all", "revision": settings["revision"]},
    )
    assert published.status_code == 200
    assert client.post(path + "/gateway/test").json() == {"tools": [OP], "gateway_id": GID}
    client.post(
        path + "/gateway",
        json={"action": "access", "visibility": "admins", "revision": published.json()["revision"]},
    ).raise_for_status()
    assert client.post(path + "/schema", json={"connection_id": "abc"}).status_code == 403
    assert client.post(path + "/gateway", json={"action": "sync", "revision": 0}).status_code == 409
    with SessionLocal() as db:
        row = cg.lookup(db, "default", AC)
        assert not cg.visible(row, "foreign")
        with pytest.raises(AppError) as denied:
            cg.access(row, "foreign", read=True)
        assert denied.value.status_code == 404
        row.settings = {**row.settings, "visibility": "selected", "projects": ["alpha"]}
        assert cg.visible(row, "alpha") and not cg.visible(row, "beta")


def test_migration_check_needs_explicit_iam_evidence(cloud):
    def agent(via):
        return SimpleNamespace(
            spec={"agent_context": {"via": via}}, status="active", name="hr", id="12345678"
        )

    cloud.iam.simulate_principal_policy.side_effect = [
        {"EvaluationResults": [{"EvalDecision": "allowed"}]},
        {"EvaluationResults": []},
        {
            "EvaluationResults": [
                {"EvalActionName": "context:" + op, "EvalDecision": "implicitDeny"}
                for op in support.GATEWAY_TOOLS
            ]
        },
    ]
    counts = cg.migration_status(
        cloud.ws, [agent("direct")] + [agent("gateway") for i in range(3)], AC
    )
    assert counts == {"direct": 1, "residual": 1, "unverified": 1, "clear": 1}


def test_gateway_runtime_refuses_missing_catalog(monkeypatch):
    runtime = spec(
        "zip_runtime", agent_context={"agent_context_id": AC, "gateway_id": GID, "via": "gateway"}
    )
    namespace = {}
    exec(support.render_strands_source(runtime), namespace)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    with pytest.raises(RuntimeError, match="unavailable"):
        namespace["agent_context_tools"](None)


def test_wildcard_cannot_reopen_unapproved_gateway_tools(cloud):
    with SessionLocal() as db:
        record = cg.manage(db, cloud.ws, AC, cmd("create"))
        cg.manage(db, cloud.ws, AC, cmd("access", record["revision"], visibility="all"))
        with pytest.raises(AppError, match="allowed_tools"):
            cg.bind(db, cloud.ws, spec(allowed_tools=["*"]), per_agent_roles=True)


def test_requiring_users_suspends_the_managed_role(cloud):
    with SessionLocal() as db:
        record = cg.manage(db, cloud.ws, AC, cmd("create"))
        locked = cg.manage(db, cloud.ws, AC, cmd("access", record["revision"], require_user=True))
        assert locked["disabled"] and not locked["verified"]
        policy = json.loads(cloud.iam.put_role_policy.call_args.kwargs["PolicyDocument"])
        assert policy["Statement"][0]["Effect"] == "Deny"
        with pytest.raises(AppError, match="End-user"):
            cg.manage(db, cloud.ws, AC, cmd("enable", locked["revision"]))


def test_initial_discovery_retries_only_transient_rpc_errors(monkeypatch):
    def error(reason):
        return AppError("aws_context.discovery_failed", "discovery", {"reason": reason})

    wait = Mock()
    monkeypatch.setattr(target.time, "sleep", wait)
    validate = Mock(side_effect=[error("rpc_error"), {"status": "READY"}, error("access_denied")])
    monkeypatch.setattr(target, "validate", validate)
    assert target.validate_after_write(None, None) == {"status": "READY"}
    with pytest.raises(AppError):
        target.validate_after_write(None, None)
    wait.assert_called_once_with(1)
    validate.side_effect = error("rpc_error")
    with pytest.raises(AppError):
        target.validate_after_write(None, None)
    assert validate.call_count == 8


def test_managed_role_only_reads_explicit_local_connector_tables(monkeypatch):
    ws = ws_ctx()
    connection = "arn:aws:glue:us-west-2:111122223333:connection/hr"
    table = "arn:aws:dynamodb:us-west-2:111122223333:table/"

    def path(arn):
        return [{"level": "glueService", "id": "DYNAMODB"}, {"level": "dynamoDbTable", "id": arn}]

    control = Mock()
    conn = control.get_connection.return_value = {
        "dataSource": {"type": "GLUE_DATA_CATALOG", "location": {"arn": connection}},
        "scope": {
            "selectors": [
                {"path": path(arn)}
                for arn in (
                    table + "tickets",
                    table + "other",
                    table + "*",
                    table.replace("us-west-2", "us-east-1") + "x",
                    table.replace("111122223333", "123456789012") + "private",
                )
            ]
        },
    }
    monkeypatch.setattr(aws_context, "_client", lambda ctx: control)
    mapping = {"connectionId": "hr"}
    detail = {"connectionMappings": [mapping]}
    assert not aws_context.resolve_sources(ws, detail)[0]

    def statements():
        sources, _ = aws_context.resolve_sources(ws, detail, gateway=True)
        return target._connector_grants(ws, sources)

    use, validate, read = statements()
    assert use["Condition"]["StringEquals"]["aws:RequestedRegion"] == ws.region
    assert validate["Resource"] == [connection.split("connection/")[0] + "catalog", connection]
    assert read["Resource"] == [table + "other", table + "tickets"]
    mapping["pathSegments"] = path(table + "tickets")
    assert statements()[-1]["Resource"] == [table + "tickets"]
    mapping["pathSegments"] = path(table + "missing")
    assert statements() == []
    mapping.pop("pathSegments")
    conn["accessConfig"] = {"iamRole": {"roleArn": "managed"}}
    assert statements() == []


def test_an_administrators_only_gateway_refuses_every_binding(cloud):
    """The detail page shows "Create an agent with it" disabled ("Set Project access
    first") while Project access is Administrators only, because the backend refuses
    the save, whoever asks, and refuses an invoke of an agent bound there. If this
    changes, the page's `newAgentState` must change with it."""
    ws = cloud.ws
    with SessionLocal() as db:
        created = cg.manage(db, ws, AC, cmd("create"))
        assert created["visibility"] == "admins"
        for project in (None, "any-project"):
            with project_context(project), pytest.raises(AppError) as refused:
                cg.bind(db, ws, spec(agent_context={"agent_context_id": AC}),
                        per_agent_roles=True)
            assert refused.value.status_code == 404
        # once the access is set, the same save passes
        cg.manage(db, ws, AC, cmd("access", created["revision"], visibility="all"))
        bound = cg.bind(db, ws, spec(agent_context={"agent_context_id": AC}),
                        per_agent_roles=True)
        assert bound.agent_context.via == "gateway"
