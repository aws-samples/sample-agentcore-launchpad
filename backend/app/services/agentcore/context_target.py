"""AWS boundary for dedicated, read-only Agent Context MCP targets."""

import json
import logging
import time

import httpx
from botocore.exceptions import ClientError

from app.core.errors import AppError
from app.services import aws_context
from app.services.agentcore import client, policy
from app.services.agentcore.context_mcp import MCP, Failed
from app.services.workspace import WorkspaceContext
from app.templates import agent_context_support as support

TARGET = support.GATEWAY_TARGET
ROLE_POLICY = "launchpad-context-read"
OWNER_TAG = "launchpad:context-owner"
PENDING = {"CREATING", "UPDATING", "SYNCHRONIZING"}
MISSING = {"ResourceNotFoundException", "NoSuchEntity"}


def require(ok: object, why: str) -> None:
    if not ok:
        raise AppError("aws_context.gateway_invalid", why, status_code=409)


def missing(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] in MISSING


def wait(read, *, deleting=False) -> dict:
    for _ in range(40):
        try:
            item = read()
        except ClientError as exc:
            if not missing(exc):
                raise
            if deleting:
                return {}
        else:
            if not deleting:
                if item["status"] == "READY":
                    return item
                require(item["status"] in PENDING, f"Gateway resource is {item['status']}")
        time.sleep(1)
    raise AppError(
        "aws_context.gateway_timeout", "Operation pending. Refresh and retry.", status_code=504
    )


def catalog(ws: WorkspaceContext, url: str, service: str) -> dict:
    try:
        with httpx.Client(timeout=20, follow_redirects=False) as http:
            return MCP(ws, http, url, service).catalog()
    except (httpx.HTTPError, Failed, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise AppError(
            "aws_context.discovery_failed",
            "MCP tool discovery failed",
            {"reason": str(exc) if isinstance(exc, Failed) else type(exc).__name__},
            status_code=502,
        ) from exc


def target_config(ws: WorkspaceContext, context_id: str, tools: list[str]) -> dict:
    endpoint = aws_context.mcp_endpoint(ws.region)
    available = catalog(ws, endpoint, aws_context.MCP_SIGNING_SERVICE)
    selected = []
    for op in tools:
        name = f"context___{op}"
        require(op in support.GATEWAY_TOOLS and name in available, "Unknown retrieval operation")
        tool = available[name]
        schema = tool["inputSchema"]
        require("agentContextId" in schema.get("required", ()), "Missing required context ID")
        schema["properties"]["agentContextId"] = {"type": "string", "enum": [context_id]}
        schema["properties"]["Region"] = {"type": "string", "enum": [ws.region]}
        schema["additionalProperties"] = False
        selected.append(
            {"name": name, "description": tool.get("description", ""), "inputSchema": schema}
        )
    return {
        "name": TARGET,
        "targetConfiguration": {
            "mcp": {
                "mcpServer": {
                    "endpoint": endpoint,
                    "mcpToolSchema": {"inlinePayload": json.dumps({"tools": selected})},
                }
            }
        },
        "credentialProviderConfigurations": [
            {
                "credentialProviderType": "GATEWAY_IAM_ROLE",
                "credentialProvider": {
                    "iamCredentialProvider": {
                        "region": ws.region,
                        "service": aws_context.MCP_SIGNING_SERVICE,
                    }
                },
            }
        ],
    }


def validate_tools(
    tools: list, context_id: str, region: str, approved: list[str], *, prefix=""
) -> None:
    expected = {f"{prefix}context___{op}" for op in approved if op in support.GATEWAY_TOOLS}
    require(
        bool(expected)
        and len(expected) == len(tools) == len(approved)
        and {t.get("name") for t in tools} == expected,
        "Gateway tool list drifted",
    )
    for tool in tools:
        schema = tool.get("inputSchema") or {}
        props = schema.get("properties") or {}
        require(
            schema.get("type") == "object"
            and schema.get("additionalProperties") is False
            and "agentContextId" in schema.get("required", [])
            and props.get("agentContextId", {}).get("enum") == [context_id]
            and props.get("Region", {}).get("enum") == [region],
            "Target must pin agentContextId and Region",
        )


def gateway(ws, row, control) -> dict:
    detail = policy.get_gateway(control, row.gateway_id)
    base = f"https://{row.gateway_id}.gateway.bedrock-agentcore.{ws.region}.amazonaws.com/mcp"
    arn = (
        f"arn:{ws.partition}:bedrock-agentcore:{ws.region}:{ws.account_id}:gateway/{row.gateway_id}"
    )
    require(
        detail.get("gatewayArn") == arn
        and detail.get("gatewayUrl") == base
        and detail.get("status") == "READY"
        and detail.get("protocolType") == "MCP"
        and detail.get("authorizerType") == "AWS_IAM"
        and not detail.get("interceptorConfigurations")
        and not detail.get("customTransformConfiguration"),
        "Expected a dedicated READY AWS_IAM MCP Gateway in this workspace",
    )
    if row.owner_key and not row.settings.get("existing_gateway"):
        require(detail["roleArn"] == role_arn(ws, row.owner_key), "Gateway role drifted")
        require(
            policy.list_tags(control, arn).get(OWNER_TAG) == row.owner_key,
            "Gateway ownership tag changed",
        )
    return detail


def validate(ws, row, *, discover=False) -> dict:
    control = client.control_client(ws)
    detail = gateway(ws, row, control)
    targets = policy.list_gateway_targets(control, row.gateway_id)
    require(
        [item["targetId"] for item in targets] == [row.target_id],
        "Gateway must have exactly the linked target",
    )
    target = policy.get_gateway_target(control, row.gateway_id, row.target_id)
    if row.owner_key:
        require(target.get("description") == marker(row), "Target ownership changed")
    server = target["targetConfiguration"].get("mcp", {}).get("mcpServer", {})
    credentials = target.get("credentialProviderConfigurations", [])
    require(
        target.get("name") == TARGET
        and target["status"] == "READY"
        and target.get("gatewayArn") == detail["gatewayArn"]
        and server.get("endpoint") == aws_context.mcp_endpoint(ws.region)
        and len(credentials) == 1
        and credentials[0]["credentialProviderType"] == "GATEWAY_IAM_ROLE",
        "Expected a READY, role-signed AWS Context MCP server target named ac",
    )
    signing = credentials[0].get("credentialProvider", {}).get("iamCredentialProvider", {})
    require(
        signing == {"region": ws.region, "service": aws_context.MCP_SIGNING_SERVICE},
        "Gateway must sign as context-mcp in this Region",
    )
    try:
        tools = json.loads(server["mcpToolSchema"]["inlinePayload"])["tools"]
    except (KeyError, ValueError, TypeError) as exc:
        raise AppError(
            "aws_context.gateway_invalid", "Static tool schema required", status_code=409
        ) from exc
    validate_tools(tools, row.context_id, ws.region, row.settings["tools"])
    if discover:
        live = catalog(ws, detail["gatewayUrl"], "bedrock-agentcore")
        validate_tools(
            list(live.values()),
            row.context_id,
            ws.region,
            row.settings["tools"],
            prefix=f"{TARGET}___",
        )
    return {"status": target["status"], "role_arn": detail["roleArn"], "url": detail["gatewayUrl"]}


def validate_after_write(ws, row) -> dict:
    """A newly READY target can briefly reject the first MCP discovery request.

    Retry only the read. A scope mismatch or an explicit denial must stop the
    operation immediately, and an inconclusive result keeps the binding closed.
    """
    for delay in (1, 2, 4, 8):
        try:
            return validate(ws, row, discover=True)
        except AppError as exc:
            if exc.code != "aws_context.discovery_failed" or exc.detail != {"reason": "rpc_error"}:
                raise
            time.sleep(delay)
    return validate(ws, row, discover=True)


def role_name(key: str) -> str:
    return f"launchpad-ctx-{key}"


def role_arn(ws, key: str) -> str:
    return f"arn:{ws.partition}:iam::{ws.account_id}:role/{role_name(key)}"


def owned_role(iam, key: str) -> dict | None:
    try:
        role = iam.get_role(RoleName=role_name(key))["Role"]
    except ClientError as exc:
        if missing(exc):
            return None
        raise
    require(
        any(tag["Key"] == OWNER_TAG and tag["Value"] == key for tag in role.get("Tags", [])),
        "Role ownership tag changed",
    )
    return role


def _connector_grants(ws, sources):
    connections = [s for s in sources if s["kind"] == "dynamodb"]
    if not connections:
        return []
    catalog_arn = f"arn:{ws.partition}:glue:{ws.region}:{ws.account_id}:catalog"
    return [
        # Glue ManagedConnector has no resource type. Pin the Region, connection
        # and actual table reads separately (AWS Context cross-account-grant guide).
        {
            "Effect": "Allow",
            "Action": ["glue:ManagedConnector"],
            "Resource": "*",
            "Condition": {"StringEquals": {"aws:RequestedRegion": ws.region}},
        },
        {
            "Effect": "Allow",
            "Action": ["glue:GetConnection"],
            "Resource": [catalog_arn, *sorted({s["arn"] for s in connections})],
        },
        {
            "Effect": "Allow",
            "Action": [
                "dynamodb:DescribeTable",
                "dynamodb:Scan",
                "dynamodb:Query",
                "dynamodb:GetItem",
                "dynamodb:PartiQLSelect",
            ],
            "Resource": sorted({t for s in connections for t in s["tables"]}),
        },
    ]


def write_policy(ws, row, detail: dict, *, disabled=False) -> list[str]:
    iam = ws.client("iam")
    key = row.owner_key
    name = role_name(key)
    if not owned_role(iam, key):
        require(not disabled, "The dedicated role is missing")
        trust = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "sts:AssumeRole",
                    "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                    "Condition": {"StringEquals": {"aws:SourceAccount": ws.account_id}},
                }
            ],
        }
        iam.create_role(
            RoleName=name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": OWNER_TAG, "Value": key}],
        )
    skipped = []
    if disabled:
        statements = [{"Effect": "Deny", "Action": "*", "Resource": "*"}]
    else:
        sources, skipped = aws_context.resolve_sources(ws, detail, gateway=True)
        grants = support.source_grants({"agent_context": {"sources": sources}})
        operations = set(row.settings["tools"])
        if operations.intersection({"AgenticRetrieveStream", "AgenticRetrieve"}):
            operations.update(support.READ_TOOLS)
        statements = [
            {
                "Effect": "Allow",
                "Action": [f"context:{op}" for op in sorted(operations)],
                "Resource": support.agent_context_arn(
                    ws.partition, ws.region, ws.account_id, row.context_id
                ),
            },
            {"Effect": "Allow", "Action": ["context-mcp:InvokeMcp"], "Resource": "*"},
            *support.source_statements(grants),
            *_connector_grants(ws, sources),
        ]
    iam.put_role_policy(
        RoleName=name,
        PolicyName=ROLE_POLICY,
        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": statements}),
    )
    return skipped


def marker(row) -> str:
    return f"Launchpad AWS Context binding {row.owner_key}"


def check_empty(ws, row):
    control = client.control_client(ws)
    gateway(ws, row, control)
    require(
        not policy.list_gateway_targets(control, row.gateway_id),
        "Choose an empty Gateway or link its existing target",
    )


def provision(db, ws, row, detail: dict) -> list[str]:
    """Persist IDs between steps so retries resume without recreating resources."""
    control = client.control_client(ws)
    config = target_config(ws, row.context_id, row.settings["tools"])
    config["description"] = marker(row)
    if row.gateway_id:
        gateway(ws, row, control)
        if row.target_id:
            current = policy.get_gateway_target(control, row.gateway_id, row.target_id)
            require(current.get("description") == marker(row), "Target ownership changed")
    skipped = [] if row.settings.get("existing_gateway") else write_policy(ws, row, detail)
    if not row.gateway_id:
        from app.services.agent_iam import retry_iam_propagation

        def create():
            return control.create_gateway(
                name=role_name(row.owner_key),
                roleArn=role_arn(ws, row.owner_key),
                authorizerType="AWS_IAM",
                protocolType="MCP",
                clientToken=row.owner_key + "-gw",
                protocolConfiguration={"mcp": {"supportedVersions": ["2025-06-18", "2025-03-26"]}},
                tags={OWNER_TAG: row.owner_key, "launchpad:project": "shared"},
            )

        created = retry_iam_propagation(create, logging.getLogger(__name__).info)
        row.gateway_id = created["gatewayId"]
        db.commit()
    wait(lambda: policy.get_gateway(control, row.gateway_id))
    gateway(ws, row, control)
    targets = policy.list_gateway_targets(control, row.gateway_id)
    require(all(t["targetId"] == row.target_id for t in targets), "Unexpected target on Gateway")
    if not row.target_id:
        created = control.create_gateway_target(
            gatewayIdentifier=row.gateway_id, clientToken=row.owner_key + "-ac", **config
        )
        row.target_id = created["targetId"]
        db.commit()
    else:
        control.update_gateway_target(
            gatewayIdentifier=row.gateway_id, targetId=row.target_id, **config
        )
    wait(lambda: policy.get_gateway_target(control, row.gateway_id, row.target_id))
    return skipped


def destroy(db, ws, row) -> None:
    """Only delete resources carrying this installation's random ownership token."""
    control = client.control_client(ws)
    if row.gateway_id:
        try:
            detail = policy.get_gateway(control, row.gateway_id)
        except ClientError as exc:
            if not missing(exc):
                raise
        else:
            arn = detail["gatewayArn"]
            external = row.settings.get("existing_gateway")
            if not external:
                require(
                    policy.list_tags(control, arn).get(OWNER_TAG) == row.owner_key
                    and detail["roleArn"] == role_arn(ws, row.owner_key),
                    "Gateway ownership changed",
                )
            targets = policy.list_gateway_targets(control, row.gateway_id)
            require(
                all(t["targetId"] == row.target_id for t in targets),
                "Gateway contains another target",
            )
            if targets:
                current = policy.get_gateway_target(control, row.gateway_id, row.target_id)
                require(current.get("description") == marker(row), "Target ownership changed")
                if targets[0]["status"] != "DELETING":
                    control.delete_gateway_target(
                        gatewayIdentifier=row.gateway_id, targetId=row.target_id
                    )
                wait(
                    lambda: policy.get_gateway_target(control, row.gateway_id, row.target_id),
                    deleting=True,
                )
            if external:
                return
            if detail["status"] != "DELETING":
                control.delete_gateway(gatewayIdentifier=row.gateway_id)
            wait(lambda: policy.get_gateway(control, row.gateway_id), deleting=True)
        row.gateway_id = row.target_id = None
        db.commit()
    if row.settings.get("existing_gateway"):
        return
    iam = ws.client("iam")
    if owned_role(iam, row.owner_key):
        name = role_name(row.owner_key)
        try:
            iam.delete_role_policy(RoleName=name, PolicyName=ROLE_POLICY)
        except ClientError as exc:
            if not missing(exc):
                raise
        iam.delete_role(RoleName=name)
