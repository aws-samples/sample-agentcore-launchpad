"""Verify the one IAM Gateway, engine and mock Lambda accepted by the Dev lab."""

from app.services.agentcore import client
from app.services.workspace import WorkspaceContext


def matches(
    ws: WorkspaceContext, *, gateway_id: str, gateway_arn: str, engine_arn: str, function_arn: str
) -> bool:
    control = client.control_client(ws)
    gateway = control.get_gateway(gatewayIdentifier=gateway_id)
    if not (
        gateway.get("status") == "READY"
        and gateway.get("authorizerType") == "AWS_IAM"
        and gateway.get("gatewayArn") == gateway_arn
        and gateway.get("protocolType") == "MCP"
        and not gateway.get("interceptorConfigurations")
        and not gateway.get("customTransformConfiguration")
        and (gateway.get("policyEngineConfiguration") or {}).get("arn") == engine_arn
    ):
        return False
    listing = control.list_gateway_targets(gatewayIdentifier=gateway_id)
    targets = listing.get("items") or []
    if len(targets) != 1 or listing.get("nextToken"):
        return False
    target = control.get_gateway_target(
        gatewayIdentifier=gateway_id, targetId=targets[0]["targetId"]
    )
    fn = target.get("targetConfiguration", {}).get("mcp", {}).get("lambda", {})
    tools = fn.get("toolSchema", {}).get("inlinePayload", [])
    if not (
        target.get("name") == "shop"
        and target.get("status") == "READY"
        and fn.get("lambdaArn") == function_arn
        and [t.get("name") for t in tools] == ["refund"]
    ):
        return False
    fields = tools[0].get("inputSchema", {})
    return set(fields.get("required", [])) == {"amount_fen", "order_id"} and {
        k: v.get("type") for k, v in fields.get("properties", {}).items()
    } == {"amount_fen": "integer", "order_id": "string"}
