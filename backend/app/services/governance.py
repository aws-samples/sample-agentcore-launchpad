"""Product rules for existing Gateway and Policy governance."""

import json
import re
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import project_context
from app.models.ledger import PolicyChange
from app.routers.auth import enabled as auth_enabled
from app.services import registry_console, user_gateways
from app.services.agentcore import policy as policy_api
from app.services.agentcore.client import control_client, iam_client
from app.services.workspace import WorkspaceContext, context_for_workspace

POLICY_IAM_ACTIONS = (
    "bedrock-agentcore:GetPolicyEngine",
    "bedrock-agentcore:AuthorizeAction",
    "bedrock-agentcore:PartiallyAuthorizeActions",
)

DANGLING_ENGINE_REASON = (
    "The referenced Policy Engine no longer exists. "
    "Create and attach a new Engine to replace the stale reference."
)

_GATEWAY_CACHE_TTL_S = 30.0
_gateway_cache: dict[str, Any] = {"key": None, "at": 0.0, "data": None}

_ENGINE_CACHE_TTL_S = 30.0
# Per workspace: the attachment is a fact about one gateway in one region.
_engine_cache: dict[str, tuple[float, str]] = {}


def attached_policy_engine_id(control: Any, workspace: WorkspaceContext) -> str:
    """:func:`read_policy_engine_id` for the policy surfaces: a failed read keeps the last
    confirmed engine, and only a cold failure counts as none."""
    engine_id = read_policy_engine_id(control, workspace)
    return last_policy_engine_id(workspace) if engine_id is None else engine_id


def last_policy_engine_id(workspace: WorkspaceContext) -> str:
    """The engine the last successful read confirmed, however long ago; "" without one."""
    cached = _engine_cache.get(workspace.id)
    return cached[1] if cached else ""


def read_policy_engine_id(control: Any, workspace: WorkspaceContext) -> str | None:
    """The Policy Engine id the workspace's configured Gateway is attached to.

    Read from the live attachment rather than from a generated config key: nothing
    has written `resources["policy_engine_id"]` since policy setup became opt-in
    (d071afa), so a fresh workspace has no such key at all and every reader of it
    would 503 forever. `""` means "no usable engine" — including the case where the
    attachment outlived the Engine.

    None when it could not be read now — unknown, whatever an older read said. A success
    answers for the cache window.
    """
    gateway_id = workspace.resources.get("gateway_id")
    if not gateway_id:
        return ""
    cached = _engine_cache.get(workspace.id)
    if cached and time.monotonic() - cached[0] < _ENGINE_CACHE_TTL_S:
        return cached[1]
    try:
        gateway = control.get_gateway(gatewayIdentifier=gateway_id)
        engine_arn = str((gateway.get("policyEngineConfiguration") or {}).get("arn") or "")
        engine_id = engine_id_from_arn(engine_arn) or ""
        if engine_id and policy_api.find_policy_engine(control, engine_id) is None:
            engine_id = ""  # the reference outlived the Engine; Policy is unusable
    except Exception:
        return None
    _engine_cache[workspace.id] = (time.monotonic(), engine_id)
    return engine_id


def require_attached_policy_engine_id(control: Any, workspace: WorkspaceContext) -> str:
    """`attached_policy_engine_id`, as a precondition for the policy surfaces."""
    engine_id = attached_policy_engine_id(control, workspace)
    if not engine_id:
        raise AppError(
            "policy.not_bootstrapped",
            "no Policy Engine is attached to this workspace's gateway — attach one "
            "from Governance first",
            status_code=503,
        )
    return engine_id


def operator_identity(settings: Settings | None = None) -> str:
    current = settings or get_settings()
    return current.auth_username if auth_enabled(current) else "local-operator"


def iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def json_snapshot(value: Any) -> Any:
    """Return a JSON-safe snapshot for the immutable audit journal."""
    return json.loads(json.dumps(value, default=iso))


def engine_id_from_arn(arn: str | None) -> str | None:
    if not arn:
        return None
    return arn.rstrip("/").rsplit("/", 1)[-1]


def invalidate_gateway_cache() -> None:
    _gateway_cache.update(key=None, at=0.0, data=None)
    # The engine attachment is a property of the gateway, so it goes stale with
    # it: an operator who has just attached an Engine must not keep being told
    # to attach one for the rest of the TTL.
    _engine_cache.clear()


def _attachability(
    gateway: dict[str, Any], workspace: WorkspaceContext
) -> dict[str, Any]:
    authorizer = gateway.get("authorizerType")
    if authorizer == "AWS_IAM":
        return {"attachable": True, "reason": None, "auth_type": "aws_iam"}
    if authorizer == "NONE":
        return {"attachable": True, "reason": None, "auth_type": "none"}
    resources = workspace.resources
    if (
        gateway.get("gatewayId") == resources.get("gateway_id")
        and resources.get("oauth_provider_arn")
    ):
        return {"attachable": True, "reason": None, "auth_type": "oauth"}
    if user_gateways.trusts_workspace_users(gateway, resources):
        return {"attachable": True, "reason": None, "auth_type": "oauth"}
    if authorizer == "CUSTOM_JWT":
        return {
            "attachable": False,
            "reason": "custom_jwt_provider_unmanaged",
            "auth_type": "oauth",
        }
    return {
        "attachable": False,
        "reason": "authorizer_unsupported",
        "auth_type": None,
    }


def _all_mcp_gateway_details(control: Any) -> list[dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for summary in policy_api.list_gateways(control):
        if summary.get("protocolType") not in (None, "MCP"):
            continue
        detail = policy_api.get_gateway(control, summary["gatewayId"])
        if detail.get("protocolType") == "MCP":
            details.append(detail)
    return details


def _engine_impact(
    gateway_details: list[dict[str, Any]],
) -> dict[str, list[dict[str, str]]]:
    impact: dict[str, list[dict[str, str]]] = {}
    for gateway in gateway_details:
        engine_arn = (gateway.get("policyEngineConfiguration") or {}).get("arn")
        if not engine_arn:
            continue
        impact.setdefault(engine_arn, []).append(
            {
                "id": gateway["gatewayId"],
                "name": gateway["name"],
                "arn": gateway["gatewayArn"],
            }
        )
    for gateways in impact.values():
        gateways.sort(key=lambda item: (item["name"], item["id"]))
    return impact


def _dangling_engine_view(
    *,
    arn: str,
    engine_id: str,
    mode: str | None,
) -> dict[str, Any]:
    """View for an attachment whose Engine was deleted out-of-band.

    The Gateway keeps the reference, so the stale ARN stays visible instead of
    reading as "not attached" — the operator has to know what to replace.
    """
    return {
        "id": engine_id,
        "arn": arn,
        "name": None,
        "status": "DELETED",
        "status_reasons": [DANGLING_ENGINE_REASON],
        "updated_at": None,
        "mode": mode,
        "missing": True,
    }


def _engine_view(
    control: Any,
    attachment: dict[str, Any],
    cache: dict[str, dict[str, Any] | None],
) -> dict[str, Any] | None:
    arn = attachment.get("arn")
    engine_id = engine_id_from_arn(arn)
    if not arn or not engine_id:
        return None
    if engine_id not in cache:
        cache[engine_id] = policy_api.find_policy_engine(control, engine_id)
    detail = cache[engine_id]
    if detail is None:
        return _dangling_engine_view(
            arn=arn,
            engine_id=engine_id,
            mode=attachment.get("mode"),
        )
    return {
        "id": engine_id,
        "arn": arn,
        "name": detail.get("name"),
        "status": detail.get("status"),
        "status_reasons": detail.get("statusReasons") or [],
        "updated_at": iso(detail.get("updatedAt")),
        "mode": attachment.get("mode"),
        "missing": False,
    }


def _gateway_summary(
    control: Any,
    gateway: dict[str, Any],
    workspace: WorkspaceContext,
    *,
    impact: dict[str, list[dict[str, str]]],
    engine_cache: dict[str, dict[str, Any] | None],
) -> dict[str, Any]:
    tags = policy_api.list_tags(control, gateway["gatewayArn"])
    targets = policy_api.list_gateway_targets(control, gateway["gatewayId"])
    attachment = gateway.get("policyEngineConfiguration") or {}
    engine_arn = attachment.get("arn")
    affected = impact.get(engine_arn, []) if engine_arn else []
    configured_gateway_id = workspace.resources.get("gateway_id")
    configured_gateway_url = workspace.resources.get("gateway_url")
    return {
        "id": gateway["gatewayId"],
        "arn": gateway["gatewayArn"],
        "name": gateway["name"],
        "url": gateway.get("gatewayUrl"),
        "description": gateway.get("description") or "",
        "status": gateway.get("status"),
        "status_reasons": gateway.get("statusReasons") or [],
        "updated_at": iso(gateway.get("updatedAt")),
        "protocol_type": gateway.get("protocolType"),
        "authorizer_type": gateway.get("authorizerType"),
        "role_arn": gateway.get("roleArn"),
        "managed": policy_api.is_managed(tags),
        "target_count": len(targets),
        "targets": [
            {
                "id": target.get("targetId"),
                "name": target.get("name"),
                "status": target.get("status"),
                "description": target.get("description") or "",
            }
            for target in targets
        ],
        "policy_engine": _engine_view(control, attachment, engine_cache),
        "shared_gateways": affected,
        "shared_engine": len(affected) > 1,
        "attachability": _attachability(gateway, workspace),
        "policy_test_available": bool(
            configured_gateway_id
            and configured_gateway_url
            and gateway["gatewayId"] == configured_gateway_id
            and gateway.get("gatewayUrl") == configured_gateway_url
        ),
    }


def list_gateway_views(
    control: Any,
    workspace: WorkspaceContext,
    *,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    cache_key = (id(control), workspace.id, workspace.region, workspace.account_id)
    if (
        not refresh
        and _gateway_cache["data"] is not None
        and _gateway_cache["key"] == cache_key
        and time.monotonic() - _gateway_cache["at"] < _GATEWAY_CACHE_TTL_S
    ):
        return _gateway_cache["data"]

    details = _all_mcp_gateway_details(control)
    impact = _engine_impact(details)
    engine_cache: dict[str, dict[str, Any] | None] = {}
    registry_id = workspace.resources.get("registry_id")
    registry_states = (
        registry_console.gateway_registry_states(
            workspace,
            gateways=details,
            registry_id=registry_id,
        )
        if registry_id
        else {}
    )
    views = [
        {
            **_gateway_summary(
                control,
                detail,
                workspace,
                impact=impact,
                engine_cache=engine_cache,
            ),
            **registry_states.get(
                detail["gatewayId"],
                {"registry_record": None, "legacy_record_count": 0},
            ),
        }
        for detail in details
    ]
    views.sort(key=lambda item: (not item["managed"], item["name"], item["id"]))
    _gateway_cache.update(key=cache_key, at=time.monotonic(), data=views)
    return views


def _require_gateway(control: Any, gateway_id: str) -> dict[str, Any]:
    try:
        gateway = policy_api.get_gateway(control, gateway_id)
    except control.exceptions.ResourceNotFoundException as exc:
        raise NotFoundError(
            "governance.gateway_not_found",
            f"Gateway {gateway_id} was not found",
        ) from exc
    if gateway.get("protocolType") != "MCP":
        raise AppError(
            "governance.gateway_unsupported",
            "Only MCP Gateways can be managed",
            status_code=409,
        )
    return gateway


def _require_managed(control: Any, gateway_id: str) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    tags = policy_api.list_tags(control, gateway["gatewayArn"])
    if not policy_api.is_managed(tags):
        raise AppError(
            "governance.gateway_not_managed",
            "Manage the Gateway before changing Registry or Policy resources",
            status_code=409,
        )
    return gateway


def manage_gateway(control: Any, gateway_id: str) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    policy_api.tag_managed(control, gateway["gatewayArn"])
    invalidate_gateway_cache()
    return {"gateway_id": gateway_id, "managed": True}


def unmanage_gateway(control: Any, gateway_id: str) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    policy_api.untag_managed(control, gateway["gatewayArn"])
    invalidate_gateway_cache()
    return {"gateway_id": gateway_id, "managed": False}


# ---- Gateway rate limits (synchronous control-plane calls) --------------------

# Fixed keys from the AgentCore dimension catalogue; `$.context.jwt.<claim>` is the
# only open-ended family and is matched by RATE_LIMIT_JWT_CLAIM below.
RATE_LIMIT_FIXED_KEYS = (
    "targetName",
    "toolName",
    "qualifiedModelId",
    "$.context.iam.principal",
    "$.context.iam.sourceIdentity",
)
RATE_LIMIT_JWT_PREFIX = "$.context.jwt."
# botocore's DimensionKey pattern for the claim part (a 1-char claim is rejected by AWS too)
RATE_LIMIT_JWT_CLAIM = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_\-.]{0,61}[a-zA-Z0-9_]$")
# metric → periods the service accepts (tokens are per-minute only; connections per-second only)
RATE_LIMIT_PERIODS: dict[str, tuple[str, ...]] = {
    "requests": ("second", "minute"),
    "tokens": ("minute",),
    "connections": ("second",),
}
RATE_LIMIT_MAX_KEYS = 10
RATE_LIMIT_MAX_ENTRIES = 1000
RATE_LIMIT_MAX_RATE = 10_000_000
RATE_LIMIT_MAX_DESCRIPTION = 512
RATE_LIMIT_WILDCARD = "*"


def _rate_limit_invalid(reason: str, message: str, **extra: Any) -> AppError:
    return AppError(
        "governance.rate_limit_invalid",
        message,
        {"reason": reason, **extra},
        status_code=422,
    )


def is_rate_limit_dimension_key(key: str) -> bool:
    if key in RATE_LIMIT_FIXED_KEYS:
        return True
    if key.startswith(RATE_LIMIT_JWT_PREFIX):
        return bool(RATE_LIMIT_JWT_CLAIM.match(key[len(RATE_LIMIT_JWT_PREFIX) :]))
    return False


def _entry_field(entry: Any, name: str) -> Any:
    """Read a field from a pydantic entry or a plain dict alike."""
    return entry.get(name) if isinstance(entry, dict) else getattr(entry, name, None)


def _rate_configs(entry: Any, metric: str) -> list[dict[str, Any]]:
    return [
        item if isinstance(item, dict) else {"rate": item.rate, "period": item.period}
        for item in (_entry_field(entry, metric) or [])
    ]


def _entry_dimensions(entry: Any) -> dict[str, str]:
    return dict(_entry_field(entry, "dimensions") or {})


def validate_rate_limit_spec(
    dimension_keys: list[str],
    entries: list[Any],
    description: str | None,
) -> list[dict[str, Any]]:
    """Check a rate-limit spec against the documented service rules.

    Runs before any AWS call so a malformed spec answers 422 with a stable
    ``detail.reason`` instead of a ``ValidationException`` that names the
    operation. Returns the ``entries`` in the exact ``LimitEntry`` wire shape
    (only the metrics that were supplied are present).
    """
    if not 1 <= len(dimension_keys) <= RATE_LIMIT_MAX_KEYS:
        raise _rate_limit_invalid(
            "dimension_keys_count",
            f"a rate limit needs 1-{RATE_LIMIT_MAX_KEYS} dimension keys",
        )
    seen: set[str] = set()
    for key in dimension_keys:
        if not is_rate_limit_dimension_key(key):
            raise _rate_limit_invalid(
                "dimension_key_unknown",
                f"{key!r} is not a Gateway rate-limit dimension key",
                key=key,
            )
        if key in seen:
            raise _rate_limit_invalid(
                "dimension_key_duplicate", f"dimension key {key!r} is listed twice", key=key
            )
        seen.add(key)
    if not 1 <= len(entries) <= RATE_LIMIT_MAX_ENTRIES:
        raise _rate_limit_invalid(
            "entries_count", f"a rate limit needs 1-{RATE_LIMIT_MAX_ENTRIES} entries"
        )
    if description is not None and len(description) > RATE_LIMIT_MAX_DESCRIPTION:
        raise _rate_limit_invalid(
            "description_too_long",
            f"description must be at most {RATE_LIMIT_MAX_DESCRIPTION} characters",
        )

    wire: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        dimensions = _entry_dimensions(entry)
        if set(dimensions) != set(dimension_keys):
            raise _rate_limit_invalid(
                "entry_dimensions_mismatch",
                f"entry {index} must set exactly the dimension keys {list(dimension_keys)}",
                index=index,
            )
        # `*` only in trailing positions: once a value is the wildcard, every later
        # (less significant) key must be the wildcard as well.
        values = [dimensions[key] for key in dimension_keys]
        if any(not value for value in values):
            raise _rate_limit_invalid(
                "entry_dimension_empty", f"entry {index} has an empty dimension value", index=index
            )
        wildcard_seen = False
        for value in values:
            if value == RATE_LIMIT_WILDCARD:
                wildcard_seen = True
            elif wildcard_seen:
                raise _rate_limit_invalid(
                    "wildcard_not_trailing",
                    f"entry {index}: '*' is only allowed in trailing dimension positions",
                    index=index,
                )
        wire_entry: dict[str, Any] = {"dimensions": dict(dimensions)}
        for metric, periods in RATE_LIMIT_PERIODS.items():
            configs = _rate_configs(entry, metric)
            if not configs:
                continue
            if len(configs) != 1:
                raise _rate_limit_invalid(
                    "rate_config_count",
                    f"entry {index}: {metric} takes exactly one rate config",
                    index=index,
                    metric=metric,
                )
            config = configs[0]
            rate = config.get("rate")
            if not isinstance(rate, int | float) or not 0 <= rate <= RATE_LIMIT_MAX_RATE:
                raise _rate_limit_invalid(
                    "rate_out_of_range",
                    f"entry {index}: {metric} rate must be between 0 and {RATE_LIMIT_MAX_RATE}",
                    index=index,
                    metric=metric,
                )
            if config.get("period") not in periods:
                raise _rate_limit_invalid(
                    "period_not_allowed",
                    f"entry {index}: {metric} accepts period {' or '.join(periods)}",
                    index=index,
                    metric=metric,
                )
            wire_entry[metric] = [{"rate": float(rate), "period": config["period"]}]
        if len(wire_entry) == 1:
            raise _rate_limit_invalid(
                "entry_no_metric",
                f"entry {index} needs at least one of requests, tokens or connections",
                index=index,
            )
        wire.append(wire_entry)
    return wire


def _rate_limit_out(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("rateLimitId"),
        "gateway_id": item.get("gatewayIdentifier"),
        "description": item.get("description") or "",
        "dimension_keys": list(item.get("dimensionKeys") or []),
        "entries": list(item.get("entries") or []),
        "status": item.get("status") or "",
        "created_at": iso(item.get("createdAt")),
        "updated_at": iso(item.get("updatedAt")),
    }


def _aws_payload(response: Any) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {}
    return {key: value for key, value in response.items() if key != "ResponseMetadata"}


def list_rate_limits(control: Any, gateway_id: str) -> dict[str, Any]:
    """Read-only: every rate limit on a Gateway, managed or not."""
    return {
        "rate_limits": [
            _rate_limit_out(item)
            for item in policy_api.list_gateway_rate_limits(control, gateway_id)
        ]
    }


def _current_rate_limit(control: Any, gateway_id: str, rate_limit_id: str) -> dict[str, Any]:
    """The prior rate limit for the ``before`` snapshot, or ``{}`` if unreadable.

    The journal must never block the mutation: a missing rate limit surfaces from
    the mutation call itself as the mapped AWS error.
    """
    try:
        return _aws_payload(policy_api.get_gateway_rate_limit(control, gateway_id, rate_limit_id))
    except Exception:
        return {}


def _journaled_control_call(
    db: Session,
    *,
    workspace_id: str,
    gateway: dict[str, Any],
    operation: str,
    before: dict[str, Any],
    requested: dict[str, Any],
    call: Callable[[], Any],
) -> dict[str, Any]:
    """Run one synchronous control-plane mutation inside a ``policy_changes`` row.

    Unlike the policy mutations there is no 202/operation hop: the row is written
    as ``running`` before the call and closed as ``succeeded``/``failed`` right
    after, so the Audit view lists it and a crash mid-call leaves a visible row.
    """
    change = PolicyChange(
        workspace_id=workspace_id,
        gateway_id=gateway["gatewayId"],
        gateway_arn=gateway["gatewayArn"],
        gateway_name=gateway["name"],
        operation=operation,
        operator=operator_identity(),
        status="running",
        before=json_snapshot(before),
        requested=json_snapshot(requested),
        started_at=datetime.now(UTC),
    )
    db.add(change)
    db.commit()
    try:
        response = _aws_payload(call())
    except Exception as exc:
        change.status = "failed"
        change.error = str(exc)
        change.completed_at = datetime.now(UTC)
        db.commit()
        raise
    change.status = "succeeded"
    change.after = json_snapshot(response)
    change.completed_at = datetime.now(UTC)
    db.commit()
    return response


def create_rate_limit(
    db: Session,
    control: Any,
    workspace_id: str,
    gateway_id: str,
    request: Any,
) -> dict[str, Any]:
    entries = validate_rate_limit_spec(
        list(request.dimension_keys), list(request.entries), request.description
    )
    gateway = _require_managed(control, gateway_id)
    requested = {
        "dimension_keys": list(request.dimension_keys),
        "entries": entries,
        "description": request.description,
    }
    response = _journaled_control_call(
        db,
        workspace_id=workspace_id,
        gateway=gateway,
        operation="rate_limit.create",
        before={},
        requested=requested,
        call=lambda: policy_api.create_gateway_rate_limit(
            control,
            gateway_id=gateway_id,
            dimension_keys=list(request.dimension_keys),
            entries=entries,
            description=request.description,
            client_token=uuid.uuid4().hex,
        ),
    )
    return _rate_limit_out(response)


def update_rate_limit(
    db: Session,
    control: Any,
    workspace_id: str,
    gateway_id: str,
    rate_limit_id: str,
    request: Any,
) -> dict[str, Any]:
    if getattr(request, "dimension_keys", None) is not None:
        raise _rate_limit_invalid(
            "dimension_keys_immutable",
            "dimension keys cannot change after creation — delete and recreate the rate limit",
        )
    gateway = _require_managed(control, gateway_id)
    before = _current_rate_limit(control, gateway_id, rate_limit_id)
    dimension_keys = list(before.get("dimensionKeys") or [])
    if not dimension_keys:
        # The prior record is unreadable (or the stub has none): derive the key set
        # from the first entry so the trailing-`*` and period rules still run.
        dimension_keys = list(_entry_dimensions(request.entries[0])) if request.entries else []
    entries = validate_rate_limit_spec(dimension_keys, list(request.entries), request.description)
    requested = {"entries": entries, "description": request.description}
    response = _journaled_control_call(
        db,
        workspace_id=workspace_id,
        gateway=gateway,
        operation="rate_limit.update",
        before=before,
        requested=requested,
        call=lambda: policy_api.update_gateway_rate_limit(
            control,
            gateway_id=gateway_id,
            rate_limit_id=rate_limit_id,
            entries=entries,
            description=request.description,
        ),
    )
    return _rate_limit_out(response)


def delete_rate_limit(
    db: Session,
    control: Any,
    workspace_id: str,
    gateway_id: str,
    rate_limit_id: str,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    before = _current_rate_limit(control, gateway_id, rate_limit_id)
    response = _journaled_control_call(
        db,
        workspace_id=workspace_id,
        gateway=gateway,
        operation="rate_limit.delete",
        before=before,
        requested={"rate_limit_id": rate_limit_id},
        call=lambda: policy_api.delete_gateway_rate_limit(
            control, gateway_id=gateway_id, rate_limit_id=rate_limit_id
        ),
    )
    return {
        "deleted": True,
        "id": response.get("rateLimitId") or rate_limit_id,
        "status": response.get("status") or "DELETING",
    }


def discover_actions(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        target: dict[str, Any],
        tool_name: str,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
    ) -> None:
        target_name = str(target.get("name") or "")
        if not target_name or not tool_name:
            return
        name = tool_name if "___" in tool_name else f"{target_name}___{tool_name}"
        if name in seen:
            return
        seen.add(name)
        actions.append(
            {
                "name": name,
                "target_id": str(target.get("targetId") or ""),
                "target_name": target_name,
                "description": description,
                "input_schema": input_schema or {},
                "verified": True,
                "source": "control_schema",
            }
        )

    for target in targets:
        mcp = (target.get("targetConfiguration") or {}).get("mcp") or {}
        lambda_schema = ((mcp.get("lambda") or {}).get("toolSchema") or {}).get(
            "inlinePayload"
        )
        if isinstance(lambda_schema, list):
            for tool in lambda_schema:
                if not isinstance(tool, dict):
                    continue
                add(
                    target,
                    str(tool.get("name") or ""),
                    str(tool.get("description") or ""),
                    tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {},
                )

        openapi = (mcp.get("openApiSchema") or {}).get("inlinePayload")
        if isinstance(openapi, str):
            try:
                document = json.loads(openapi)
            except json.JSONDecodeError:
                document = {}
            for path_item in (document.get("paths") or {}).values():
                if not isinstance(path_item, dict):
                    continue
                for operation in path_item.values():
                    if isinstance(operation, dict) and operation.get("operationId"):
                        add(
                            target,
                            str(operation["operationId"]),
                            str(operation.get("description") or operation.get("summary") or ""),
                        )

        static_mcp = ((mcp.get("mcpServer") or {}).get("mcpToolSchema") or {}).get(
            "inlinePayload"
        )
        if isinstance(static_mcp, str):
            try:
                document = json.loads(static_mcp)
            except json.JSONDecodeError:
                document = {}
            for tool in document.get("tools") or []:
                if isinstance(tool, dict):
                    add(
                        target,
                        str(tool.get("name") or ""),
                        str(tool.get("description") or ""),
                        tool.get("inputSchema")
                        if isinstance(tool.get("inputSchema"), dict)
                        else {},
                    )

        smithy = (mcp.get("smithyModel") or {}).get("inlinePayload")
        if isinstance(smithy, str):
            try:
                document = json.loads(smithy)
            except json.JSONDecodeError:
                document = {}
            for shape_name, shape in (document.get("shapes") or {}).items():
                if isinstance(shape, dict) and shape.get("type") == "operation":
                    add(target, str(shape_name).rsplit("#", 1)[-1])

        for configuration in (mcp.get("connector") or {}).get("configurations") or []:
            if isinstance(configuration, dict) and configuration.get("name"):
                add(
                    target,
                    str(configuration["name"]),
                    str(configuration.get("description") or ""),
                )

    return sorted(actions, key=lambda item: item["name"])


def iam_preflight(
    iam: Any,
    *,
    role_arn: str | None,
    engine_arn: str,
    gateway_arn: str,
) -> dict[str, Any]:
    statements = [
        {
            "Effect": "Allow",
            "Action": ["bedrock-agentcore:GetPolicyEngine"],
            "Resource": engine_arn,
        },
        {
            "Effect": "Allow",
            "Action": [
                "bedrock-agentcore:AuthorizeAction",
                "bedrock-agentcore:PartiallyAuthorizeActions",
            ],
            "Resource": [engine_arn, gateway_arn],
        },
    ]
    if not role_arn:
        return {
            "status": "unknown",
            "missing_actions": list(POLICY_IAM_ACTIONS),
            "reason": "gateway_role_missing",
            "remediation": {"Version": "2012-10-17", "Statement": statements},
        }
    try:
        engine_response = iam.simulate_principal_policy(
            PolicySourceArn=role_arn,
            ActionNames=["bedrock-agentcore:GetPolicyEngine"],
            ResourceArns=[engine_arn],
        )
        authorization_response = iam.simulate_principal_policy(
            PolicySourceArn=role_arn,
            ActionNames=[
                "bedrock-agentcore:AuthorizeAction",
                "bedrock-agentcore:PartiallyAuthorizeActions",
            ],
            ResourceArns=[engine_arn, gateway_arn],
        )
    except (ClientError, BotoCoreError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code")
            if isinstance(exc, ClientError)
            else type(exc).__name__
        )
        return {
            "status": "unknown",
            "missing_actions": list(POLICY_IAM_ACTIONS),
            "reason": "simulation_denied",
            "operator_error": code,
            "remediation": {"Version": "2012-10-17", "Statement": statements},
        }
    decisions: dict[str, list[str]] = {}
    for response in (engine_response, authorization_response):
        for result in response.get("EvaluationResults") or []:
            action = result.get("EvalActionName")
            if action in POLICY_IAM_ACTIONS:
                decisions.setdefault(action, []).append(result.get("EvalDecision"))
    missing = [
        action
        for action in POLICY_IAM_ACTIONS
        if not decisions.get(action)
        or any(decision != "allowed" for decision in decisions[action])
    ]
    return {
        "status": "fail" if missing else "pass",
        "missing_actions": missing,
        "reason": "role_permissions_missing" if missing else None,
        "remediation": {"Version": "2012-10-17", "Statement": statements},
    }


def external_tools_list_command(
    gateway: dict[str, Any],
    workspace: WorkspaceContext,
) -> str | None:
    """Operator-side ``tools/list`` template for external CUSTOM_JWT Gateways.

    Launchpad never accepts, stores, or proxies an external bearer token, so
    dynamic targets whose exact actions are unavailable from the control plane
    are discovered by the operator outside the console. The template only
    references an operator-side environment variable.
    """
    url = gateway.get("gatewayUrl")
    if gateway.get("authorizerType") != "CUSTOM_JWT" or not url:
        return None
    if gateway.get("gatewayId") == workspace.resources.get("gateway_id"):
        return None
    return (
        f"curl -sS -X POST '{url}' \\\n"
        '  -H "Authorization: Bearer $GATEWAY_ACCESS_TOKEN" \\\n'
        "  -H 'Content-Type: application/json' \\\n"
        "  -H 'Accept: application/json, text/event-stream' \\\n"
        '  -d \'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\''
    )


# Target statuses SynchronizeGatewayTargets accepts. CREATING/UPDATING/DELETING are
# transient, SYNCHRONIZING is already in flight, and the three *_PENDING_AUTH
# states are refused by the service until the operator completes authorization.
SYNCHRONIZABLE_TARGET_STATUSES = frozenset(
    {"READY", "SYNCHRONIZE_UNSUCCESSFUL", "UPDATE_UNSUCCESSFUL", "FAILED"}
)
PENDING_AUTH_TARGET_STATUSES = frozenset(
    {"CREATE_PENDING_AUTH", "UPDATE_PENDING_AUTH", "SYNCHRONIZE_PENDING_AUTH"}
)


def _mcp_server_config(target: dict[str, Any]) -> dict[str, Any] | None:
    mcp = (target.get("targetConfiguration") or {}).get("mcp") or {}
    server = mcp.get("mcpServer")
    return server if isinstance(server, dict) else None


def target_sync_gate(target: dict[str, Any]) -> str | None:
    """Why SynchronizeGatewayTargets would refuse this target, or ``None``.

    Mirrors the documented service rules so the console never re-derives them:
    only MCP-server targets sync (Lambda/OpenAPI/Smithy/connector schemas are
    static by construction), a static ``mcpToolSchema`` disables sync, and the
    target must be settled (``READY`` or one of the unsuccessful/failed states).
    """
    server = _mcp_server_config(target)
    if server is None:
        return "not_mcp_server"
    if server.get("mcpToolSchema") is not None:
        return "static_tool_schema"
    status = (target.get("status") or "").upper()
    if status in PENDING_AUTH_TARGET_STATUSES:
        return "pending_auth"
    if status == "SYNCHRONIZING":
        return "synchronizing"
    if status not in SYNCHRONIZABLE_TARGET_STATUSES:
        return "not_ready"
    return None


TARGET_PROTOCOLS = ("mcp", "http", "inference")
"""``TargetConfiguration`` union members (bedrock-agentcore-control 2023-06-05).

Each protocol is itself a union: ``mcp{openApiSchema, smithyModel, lambda,
mcpServer, apiGateway, connector}``, ``http{agentcoreRuntime, passthrough,
connector}``, ``inference{connector, provider}``. Only the protocol list is pinned
here — the variant is whatever single key AWS set, so a future union member
surfaces as ``variant=<key>`` instead of raising.
"""


def target_kind(target: dict[str, Any]) -> dict[str, Any]:
    """``{"protocol": "mcp"|"http"|"inference"|"unknown", "variant": <union key>|None}``.

    Pure projection of ``targetConfiguration``; tolerant by design — an empty or
    unrecognized configuration maps to ``{"protocol": "unknown", "variant": None}``
    and an unrecognized top-level key to ``{"protocol": <key>, "variant": None}``.
    """
    configuration = target.get("targetConfiguration")
    if not isinstance(configuration, dict) or not configuration:
        return {"protocol": "unknown", "variant": None}
    protocol = next((key for key in TARGET_PROTOCOLS if key in configuration), None)
    if protocol is None:
        protocol = next(iter(configuration))
        return {"protocol": str(protocol), "variant": None}
    members = configuration.get(protocol)
    variant = None
    if isinstance(members, dict):
        variant = next((str(key) for key, value in members.items() if value is not None), None)
    return {"protocol": protocol, "variant": variant}


def _target_projection(target: dict[str, Any]) -> dict[str, Any]:
    """The console's view of one GatewayTarget (detail + sync response)."""
    server = _mcp_server_config(target) or {}
    reason = target_sync_gate(target)
    return {
        "id": target.get("targetId"),
        "name": target.get("name"),
        "status": target.get("status"),
        "status_reasons": target.get("statusReasons") or [],
        "description": target.get("description") or "",
        "kind": target_kind(target),
        "listing_mode": server.get("listingMode"),
        "last_synchronized_at": iso(target.get("lastSynchronizedAt")),
        "synchronizable": reason is None,
        "not_synchronizable_reason": reason,
    }


def actions_uncovered_targets(targets: list[dict[str, Any]]) -> list[str]:
    """Names of targets whose protocol carries no tool schema (``http`` / ``inference``).

    ``discover_actions`` only reads MCP schemas, so these targets legitimately
    contribute zero actions; the detail surfaces them so an empty ACTIONS cell is
    not misread as a discovery failure.
    """
    return [
        str(target.get("name") or target.get("targetId") or "")
        for target in targets
        if target_kind(target)["protocol"] in ("http", "inference")
    ]


def synchronize_target(
    db: Session,
    control: Any,
    workspace_id: str,
    gateway_id: str,
    target_id: str,
) -> dict[str, Any]:
    """Re-fetch a dynamic MCP-server target's tool list (SynchronizeGatewayTargets).

    Gates run before any mutating AWS call: the Gateway must be managed and the
    target must be synchronizable (``409 governance.target_not_synchronizable``
    with ``detail.reason``). The call is journaled inline like the rate-limit
    mutations; AWS ``ConflictException`` reaches the client as ``409 aws.conflict``.
    """
    gateway = _require_managed(control, gateway_id)
    # A missing target surfaces as 404 through the shared ClientError envelope.
    current = _aws_payload(policy_api.get_gateway_target(control, gateway_id, target_id))
    reason = target_sync_gate(current)
    if reason is not None:
        raise AppError(
            "governance.target_not_synchronizable",
            f"Target {current.get('name') or target_id} cannot be synchronized ({reason})",
            status_code=409,
            detail={"reason": reason, "target_id": target_id, "status": current.get("status")},
        )
    response = _journaled_control_call(
        db,
        workspace_id=workspace_id,
        gateway=gateway,
        operation="target.synchronize",
        before=_target_projection(current),
        requested={"target_id": target_id, "target_name": current.get("name")},
        call=lambda: policy_api.synchronize_gateway_target(control, gateway_id, target_id),
    )
    # The 202 body may lag the accepted state; fall back to the pre-call fields.
    return _target_projection({**current, **response})


def gateway_detail(
    control: Any,
    iam: Any,
    gateway_id: str,
    workspace: WorkspaceContext,
) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    all_gateways = _all_mcp_gateway_details(control)
    impact = _engine_impact(all_gateways)
    engine_cache: dict[str, dict[str, Any] | None] = {}
    summary = _gateway_summary(
        control,
        gateway,
        workspace,
        impact=impact,
        engine_cache=engine_cache,
    )
    registry_id = workspace.resources.get("registry_id")
    registry_state = (
        registry_console.gateway_registry_states(
            workspace,
            gateways=[gateway],
            registry_id=registry_id,
        ).get(gateway_id)
        if registry_id
        else None
    )
    targets = policy_api.list_gateway_target_details(control, gateway_id)
    attachment = gateway.get("policyEngineConfiguration") or {}
    engine_arn = attachment.get("arn")
    preflight = None
    if engine_arn:
        preflight = iam_preflight(
            iam,
            role_arn=gateway.get("roleArn"),
            engine_arn=engine_arn,
            gateway_arn=gateway["gatewayArn"],
        )
    return {
        **summary,
        **(registry_state or {"registry_record": None, "legacy_record_count": 0}),
        "authorizer_configuration": gateway.get("authorizerConfiguration"),
        "protocol_configuration": gateway.get("protocolConfiguration"),
        "targets": [_target_projection(target) for target in targets],
        "actions": discover_actions(targets),
        "actions_uncovered_targets": actions_uncovered_targets(targets),
        "iam_preflight": preflight,
        "external_tools_list_command": external_tools_list_command(gateway, workspace),
    }


def assert_managed_gateway(control: Any, gateway_id: str) -> dict[str, Any]:
    return _require_managed(control, gateway_id)


def _gateway_registry_input(
    control: Any,
    gateway: dict[str, Any],
) -> dict[str, Any]:
    gateway_url = gateway.get("gatewayUrl")
    if not gateway_url:
        raise AppError(
            "governance.gateway_unsupported",
            "Gateway has no streamable MCP endpoint",
            status_code=409,
        )
    targets = policy_api.list_gateway_target_details(control, gateway["gatewayId"])
    return {
        "gateway_id": gateway["gatewayId"],
        "gateway_name": gateway["name"],
        "gateway_url": gateway_url,
        "target_names": [
            target["name"] for target in targets if target.get("name")
        ],
        "actions": discover_actions(targets),
    }


def gateway_registry_preview(
    control: Any,
    gateway_id: str,
    workspace: WorkspaceContext,
    *,
    record_name: str | None = None,
) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    return registry_console.gateway_registry_preview(
        workspace,
        **_gateway_registry_input(control, gateway),
        record_name=record_name,
    )


def import_gateway_registry(
    control: Any,
    gateway_id: str,
    request: Any,
    workspace: WorkspaceContext,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    result = registry_console.import_gateway_record(
        workspace,
        **_gateway_registry_input(control, gateway),
        record_name=request.record_name,
        apply_update=request.apply_update,
    )
    invalidate_gateway_cache()
    return result


def retire_gateway_legacy_records(
    control: Any,
    gateway_id: str,
    request: Any,
    workspace: WorkspaceContext,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    registry_id = workspace.resources.get("registry_id")
    states = registry_console.gateway_registry_states(
        workspace,
        gateways=[gateway],
        registry_id=registry_id,
    )
    gateway_record = states.get(gateway_id, {}).get("registry_record")
    if not gateway_record:
        raise AppError(
            "governance.registry_record_not_approved",
            "Gateway-level Registry record was not found",
            status_code=409,
        )
    result = registry_console.retire_legacy_gateway_records(
        workspace,
        gateway_record_id=gateway_record["record_id"],
        legacy_record_ids=request.record_ids,
        registry_id=registry_id,
    )
    invalidate_gateway_cache()
    return result


def assert_shared_engine_acknowledged(
    control: Any,
    engine_arn: str,
    acknowledged_gateway_ids: list[str],
) -> list[dict[str, str]]:
    impact = _engine_impact(_all_mcp_gateway_details(control)).get(engine_arn, [])
    expected = {gateway["id"] for gateway in impact}
    if set(acknowledged_gateway_ids) != expected:
        raise AppError(
            "governance.shared_engine_changed",
            "The Gateways sharing this Policy Engine changed; review the impact again",
            {"shared_gateways": impact},
            status_code=409,
        )
    return impact


class PartialOperation(RuntimeError):
    def __init__(self, message: str, after: dict[str, Any]):
        super().__init__(message)
        self.after = after


def _normalized_at(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _assert_updated_at(expected: Any, live: Any, label: str) -> None:
    if _normalized_at(expected) != _normalized_at(live):
        raise AppError(
            "governance.concurrent_change",
            f"{label} changed after it was loaded; refresh before retrying",
            {"expected": iso(expected), "current": iso(live)},
            status_code=409,
        )


def _assert_gateway_ready(gateway: dict[str, Any]) -> None:
    if gateway.get("status") != "READY":
        raise AppError(
            "governance.gateway_not_ready",
            f"Gateway is {gateway.get('status')}; wait for READY",
            {"status_reasons": gateway.get("statusReasons") or []},
            status_code=409,
        )


def _statement(detail: dict[str, Any]) -> str:
    definition = detail.get("definition") or {}
    return (
        (definition.get("cedar") or {}).get("statement")
        or (definition.get("policy") or {}).get("statement")
        or ""
    )


def _policy_snapshot(detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": detail.get("policyId"),
        "arn": detail.get("policyArn"),
        "name": detail.get("name"),
        "status": detail.get("status"),
        "status_reasons": detail.get("statusReasons") or [],
        "enforcement_mode": detail.get("enforcementMode"),
        "statement": _statement(detail),
        "description": detail.get("description") or "",
        "updated_at": iso(detail.get("updatedAt")),
    }


def _gateway_policy_snapshot(gateway: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": gateway.get("gatewayId"),
        "arn": gateway.get("gatewayArn"),
        "name": gateway.get("name"),
        "status": gateway.get("status"),
        "updated_at": iso(gateway.get("updatedAt")),
        "policy_engine_configuration": json_snapshot(
            gateway.get("policyEngineConfiguration")
        ),
    }


def _engine_snapshot(engine: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": engine.get("policyEngineId"),
        "arn": engine.get("policyEngineArn"),
        "name": engine.get("name"),
        "status": engine.get("status"),
        "status_reasons": engine.get("statusReasons") or [],
        "updated_at": iso(engine.get("updatedAt")),
    }


def _attached_engine(
    control: Any,
    gateway: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    attachment = gateway.get("policyEngineConfiguration") or {}
    engine_id = engine_id_from_arn(attachment.get("arn"))
    if not engine_id:
        raise AppError(
            "governance.policy_engine_missing",
            "Attach a Policy Engine before managing policies",
            status_code=409,
        )
    engine = policy_api.find_policy_engine(control, engine_id)
    if engine is None:
        raise AppError(
            "governance.policy_engine_deleted",
            DANGLING_ENGINE_REASON,
            {"engine_id": engine_id, "engine_arn": attachment.get("arn")},
            status_code=409,
        )
    if engine.get("status") != "ACTIVE":
        raise AppError(
            "governance.policy_not_settled",
            f"Policy Engine is {engine.get('status')}; wait for ACTIVE",
            {"status_reasons": engine.get("statusReasons") or []},
            status_code=409,
        )
    return attachment, engine


def _assert_shared_for_mutation(
    control: Any,
    engine_arn: str,
    acknowledged_gateway_ids: list[str],
) -> list[dict[str, str]]:
    impact = _engine_impact(_all_mcp_gateway_details(control)).get(engine_arn, [])
    if len(impact) <= 1:
        return impact
    expected = {gateway["id"] for gateway in impact}
    if set(acknowledged_gateway_ids) != expected:
        raise AppError(
            "governance.shared_engine_changed",
            "Confirm every Gateway affected by this shared Policy Engine",
            {"shared_gateways": impact},
            status_code=409,
        )
    return impact


def _change_out(change: PolicyChange) -> dict[str, Any]:
    return {
        "id": change.id,
        "gateway_id": change.gateway_id,
        "gateway_name": change.gateway_name,
        "engine_id": change.engine_id,
        "policy_id": change.policy_id,
        "candidate_policy_id": change.candidate_policy_id,
        "operation": change.operation,
        "operator": change.operator,
        "status": change.status,
        "before": change.before,
        "requested": change.requested,
        "after": change.after,
        "expected_updated_at": change.expected_updated_at,
        "override_reason": change.override_reason,
        "error": change.error,
        "created_at": iso(change.created_at),
        "started_at": iso(change.started_at),
        "completed_at": iso(change.completed_at),
    }


def _new_change(
    db: Session,
    *,
    workspace_id: str,
    gateway: dict[str, Any],
    operation: str,
    before: dict[str, Any],
    requested: dict[str, Any],
    engine: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
    override_reason: str | None = None,
) -> PolicyChange:
    with project_context(None):  # the lock is the shared gateway's, not a project's
        running = (
            db.query(PolicyChange)
            .filter(
                PolicyChange.gateway_id == gateway["gatewayId"],
                PolicyChange.status.in_(("pending", "running")),
            )
            .first()
        )
    if running is not None:
        raise AppError(
            "governance.operation_in_flight",
            f"Operation {running.id} is still {running.status}",
            {"operation": _change_out(running)},
            status_code=409,
        )
    change = PolicyChange(
        workspace_id=workspace_id,
        gateway_id=gateway["gatewayId"],
        gateway_arn=gateway["gatewayArn"],
        gateway_name=gateway["name"],
        engine_id=(engine or {}).get("policyEngineId"),
        engine_arn=(engine or {}).get("policyEngineArn"),
        policy_id=(policy or {}).get("policyId"),
        policy_name=(policy or {}).get("name"),
        operation=operation,
        operator=operator_identity(),
        status="pending",
        before=json_snapshot(before),
        requested=json_snapshot(requested),
        expected_updated_at=requested.get("expected_gateway_updated_at")
        or requested.get("expected_policy_updated_at"),
        override_reason=override_reason,
    )
    db.add(change)
    db.commit()
    db.refresh(change)
    return change


def get_operation(db: Session, workspace_id: str, operation_id: str) -> dict[str, Any]:
    change = db.get(PolicyChange, operation_id)
    # Another workspace's operation reads as absent: its snapshots carry that
    # environment's gateway, engine and policy content.
    if change is None or change.workspace_id != workspace_id:
        raise NotFoundError(
            "governance.operation_not_found",
            f"Operation {operation_id} was not found",
        )
    return _change_out(change)


def list_audit(
    db: Session, workspace_id: str, gateway_id: str
) -> list[dict[str, Any]]:
    """This workspace's change history for a gateway.

    `gateway_id` is caller-supplied, so the workspace predicate is what keeps a
    member from reading another environment's policy history by naming its
    gateway.
    """
    return [
        _change_out(change)
        for change in (
            db.query(PolicyChange)
            .filter(
                PolicyChange.workspace_id == workspace_id,
                PolicyChange.gateway_id == gateway_id,
            )
            .order_by(PolicyChange.created_at.desc())
            .limit(100)
            .all()
        )
    ]


def policies_view(
    control: Any,
    gateway_id: str,
    *,
    db: Session | None = None,
) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    attachment = gateway.get("policyEngineConfiguration") or {}
    engine_id = engine_id_from_arn(attachment.get("arn"))
    if not engine_id:
        return {
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": None,
            "policies": [],
        }
    engine = policy_api.find_policy_engine(control, engine_id)
    if engine is None:
        # The Engine behind the reference is gone, so there is nothing to list.
        return {
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _dangling_engine_view(
                arn=attachment["arn"],
                engine_id=engine_id,
                mode=attachment.get("mode"),
            ),
            "policies": [],
        }
    relations: dict[str, dict[str, str]] = {}
    if db is not None:
        rows = (
            db.query(PolicyChange)
            .filter(
                PolicyChange.gateway_id == gateway_id,
                PolicyChange.candidate_policy_id.is_not(None),
            )
            .order_by(PolicyChange.created_at.desc())
            .all()
        )
        for row in rows:
            if row.candidate_policy_id and row.policy_id:
                relations.setdefault(
                    row.candidate_policy_id,
                    {"candidate_for": row.policy_id, "audit_id": row.id},
                )
                relations.setdefault(
                    row.policy_id,
                    {"candidate_id": row.candidate_policy_id, "audit_id": row.id},
                )
    policies = []
    from app.services.policy_guardrails import policy_kind

    for summary in policy_api.list_policies(control, engine_id):
        detail = policy_api.get_policy(control, engine_id, summary["policyId"])
        snapshot = _policy_snapshot(detail)
        policies.append(
            {
                **snapshot,
                **policy_kind(snapshot["statement"]),
                **relations.get(detail["policyId"], {}),
            }
        )
    policies.sort(key=lambda item: (item["name"] or "", item["id"] or ""))
    return {
        "gateway": _gateway_policy_snapshot(gateway),
        "engine": {
            **_engine_snapshot(engine),
            "mode": attachment.get("mode"),
            "missing": False,
        },
        "policies": policies,
    }


def queue_engine_attach(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    gateway_id: str,
    request: Any,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    attachment = gateway.get("policyEngineConfiguration") or {}
    engine = None
    dangling = None
    if attachment.get("arn"):
        engine_id = engine_id_from_arn(attachment["arn"])
        engine = policy_api.find_policy_engine(control, engine_id) if engine_id else None
        if engine is None and engine_id:
            # A reference to a deleted Engine is not an attachment: the operation
            # creates a new Engine and replaces the stale ARN.
            dangling = _dangling_engine_view(
                arn=attachment["arn"],
                engine_id=engine_id,
                mode=attachment.get("mode"),
            )
    requested = request.model_dump(mode="json")
    requested["engine_name"] = request.name or _default_engine_name(gateway)
    if dangling:
        requested["replaced_engine_arn"] = dangling["arn"]
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        operation="engine_attach",
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine) if engine else dangling,
        },
        requested=requested,
        override_reason=request.override_reason,
    )
    return _change_out(change)


def _assert_guardrail_statement(
    control: Any,
    gateway: dict[str, Any],
    statement: str,
    *,
    required: bool = False,
    exclude_policy_id: str | None = None,
) -> None:
    """Refuse a guardrail statement the service would reject, before any job runs.

    CreatePolicy rejects most guardrail mistakes synchronously, but only after the
    202 hop, inside the background job; checking here returns the reasons to the
    editor (422 ``governance.guardrail_invalid``) instead of a failed operation.
    """
    from app.services import policy_guardrails

    if required and not policy_api.is_guardrail_statement(statement):
        raise AppError(
            "governance.guardrail_required",
            "A guardrail policy needs a guardrail effect or a `when guardrails` condition",
            status_code=422,
        )
    result = policy_guardrails.validate_for_gateway(
        control, gateway, statement, exclude_policy_id=exclude_policy_id
    )
    policy_guardrails.assert_valid(result)


def queue_policy_create(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    gateway_id: str,
    request: Any,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    attachment, engine = _attached_engine(control, gateway)
    _assert_shared_for_mutation(
        control,
        attachment["arn"],
        request.acknowledged_gateway_ids,
    )
    _assert_guardrail_statement(
        control,
        gateway,
        request.statement,
        required=getattr(request, "authorization_model", None) == "guardrail",
    )
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        operation="policy_create",
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine),
        },
        requested=request.model_dump(mode="json"),
        # the editor collects a justification for a zero-evidence change; it has
        # to reach the audit column or the audit entry reads "OVERRIDE REASON -"
        override_reason=request.override_reason,
    )
    return _change_out(change)


def queue_policy_update(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    gateway_id: str,
    policy_id: str,
    request: Any,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    attachment, engine = _attached_engine(control, gateway)
    detail = policy_api.get_policy(control, engine["policyEngineId"], policy_id)
    _assert_updated_at(
        request.expected_policy_updated_at,
        detail.get("updatedAt"),
        "Policy",
    )
    _assert_shared_for_mutation(
        control,
        attachment["arn"],
        request.acknowledged_gateway_ids,
    )
    _assert_guardrail_statement(
        control, gateway, request.statement, exclude_policy_id=detail.get("policyId")
    )
    operation = (
        "policy_candidate_create"
        if detail.get("enforcementMode") == "ACTIVE"
        else "policy_update"
    )
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        policy=detail,
        operation=operation,
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine),
            "policy": _policy_snapshot(detail),
        },
        requested=request.model_dump(mode="json"),
        override_reason=request.override_reason,
    )
    return _change_out(change)


def _assert_policy_deletable(
    gateway: dict[str, Any],
    detail: dict[str, Any],
) -> None:
    attachment = gateway.get("policyEngineConfiguration") or {}
    if attachment.get("mode") == "ENFORCE" and detail.get("enforcementMode") == "ACTIVE":
        raise AppError(
            "governance.policy_delete_enforced",
            "Cannot delete an ACTIVE Policy while the Gateway is in ENFORCE mode; "
            "roll the Policy back to LOG_ONLY first",
            status_code=409,
        )


def queue_policy_delete(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    gateway_id: str,
    policy_id: str,
    request: Any,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    attachment, engine = _attached_engine(control, gateway)
    detail = policy_api.get_policy(control, engine["policyEngineId"], policy_id)
    _assert_updated_at(
        request.expected_policy_updated_at,
        detail.get("updatedAt"),
        "Policy",
    )
    _assert_shared_for_mutation(
        control,
        attachment["arn"],
        request.acknowledged_gateway_ids,
    )
    _assert_policy_deletable(gateway, detail)
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        policy=detail,
        operation="policy_delete",
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine),
            "policy": _policy_snapshot(detail),
        },
        requested=request.model_dump(mode="json"),
        override_reason=request.override_reason,
    )
    return _change_out(change)


def _candidate_relation(
    db: Session,
    gateway_id: str,
    policy_id: str,
    audit_id: str | None = None,
) -> PolicyChange | None:
    query = db.query(PolicyChange).filter(
        PolicyChange.gateway_id == gateway_id,
        PolicyChange.candidate_policy_id.is_not(None),
        or_(
            PolicyChange.policy_id == policy_id,
            PolicyChange.candidate_policy_id == policy_id,
        ),
    )
    if audit_id:
        query = query.filter(PolicyChange.id == audit_id)
    return query.order_by(PolicyChange.created_at.desc()).first()


def queue_policy_transition(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    gateway_id: str,
    policy_id: str,
    request: Any,
    *,
    rollback: bool,
    evidence_count: int,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    attachment, engine = _attached_engine(control, gateway)
    _assert_shared_for_mutation(
        control,
        attachment["arn"],
        request.acknowledged_gateway_ids,
    )
    relation = _candidate_relation(db, gateway_id, policy_id, request.audit_id)
    requested = request.model_dump(mode="json")
    requested["evidence_count"] = evidence_count
    policies: dict[str, Any] = {}
    selected = policy_api.get_policy(control, engine["policyEngineId"], policy_id)
    _assert_updated_at(
        request.expected_policy_updated_at,
        selected.get("updatedAt"),
        "Policy",
    )
    policies["selected"] = _policy_snapshot(selected)
    if relation and relation.policy_id and relation.candidate_policy_id:
        original = policy_api.get_policy(
            control,
            engine["policyEngineId"],
            relation.policy_id,
        )
        candidate = policy_api.get_policy(
            control,
            engine["policyEngineId"],
            relation.candidate_policy_id,
        )
        policies.update(
            original=_policy_snapshot(original),
            candidate=_policy_snapshot(candidate),
        )
        requested.update(
            original_policy_id=relation.policy_id,
            candidate_policy_id=relation.candidate_policy_id,
            relation_audit_id=relation.id,
        )
    elif rollback:
        snapshot_query = db.query(PolicyChange).filter(
            PolicyChange.gateway_id == gateway_id,
            PolicyChange.policy_id == policy_id,
            PolicyChange.status.in_(("succeeded", "partial")),
        )
        if request.audit_id:
            snapshot_query = snapshot_query.filter(PolicyChange.id == request.audit_id)
        snapshot = snapshot_query.order_by(PolicyChange.created_at.desc()).first()
        before = (snapshot.before if snapshot else None) or {}
        snapshot_policy = before.get("policy") or (before.get("policies") or {}).get(
            "selected"
        )
        if not snapshot_policy:
            raise AppError(
                "governance.rollback_unavailable",
                "No audited Policy snapshot is available for rollback",
                status_code=409,
            )
        requested["snapshot_policy"] = snapshot_policy
        requested["snapshot_audit_id"] = snapshot.id
    if not rollback:
        _assert_evidence_or_override(gateway, requested)
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        policy=selected,
        operation="policy_rollback" if rollback else "policy_promote",
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine),
            "policies": policies,
        },
        requested=requested,
        override_reason=request.override_reason,
    )
    return _change_out(change)


def queue_gateway_mode(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    iam: Any,
    gateway_id: str,
    request: Any,
    *,
    evidence_count: int,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    _, engine = _attached_engine(control, gateway)
    preflight = iam_preflight(
        iam,
        role_arn=gateway.get("roleArn"),
        engine_arn=engine["policyEngineArn"],
        gateway_arn=gateway["gatewayArn"],
    )
    if request.mode == "ENFORCE" and preflight["status"] != "pass":
        raise AppError(
            f"governance.iam_preflight_{preflight['status']}",
            "Gateway role cannot be verified for Policy evaluation",
            preflight,
            status_code=409,
        )
    requested = request.model_dump(mode="json")
    requested["evidence_count"] = evidence_count
    if request.mode == "ENFORCE":
        if request.confirmation_name != gateway["name"]:
            raise AppError(
                "governance.confirmation_mismatch",
                "Type the exact Gateway name to enable ENFORCE",
                status_code=409,
            )
        _assert_evidence_or_override(gateway, requested)
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        operation="gateway_mode",
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine),
            "iam_preflight": preflight,
        },
        requested=requested,
        override_reason=request.override_reason,
    )
    return _change_out(change)


def _assert_evidence_or_override(
    gateway: dict[str, Any],
    requested: dict[str, Any],
) -> None:
    if int(requested.get("evidence_count") or 0) > 0:
        return
    if (
        requested.get("confirmation_name") != gateway["name"]
        or not str(requested.get("override_reason") or "").strip()
    ):
        raise AppError(
            "governance.evidence_required",
            "At least one matching LOG_ONLY decision is required",
            {"evidence_count": 0},
            status_code=409,
        )


def _default_engine_name(gateway: dict[str, Any]) -> str:
    """Name a new Policy Engine after the Gateway's unique id, not its name.

    Engine names are unique per account and Region, and a Gateway name is not: a
    redeployed stack recreates ``launchpad-gw`` under a new id while an earlier
    deployment's ``launchpad_gw_policy`` may still exist, and CreatePolicyEngine
    then fails with a ConflictException. The id suffix keeps the name distinct.
    """
    base = _resource_name(str(gateway.get("gatewayId") or gateway["name"]))
    return f"{base[:41]}_policy"


def _resource_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", value)
    cleaned = re.sub(r"^[^A-Za-z]+", "", cleaned)
    return (cleaned or "launchpad_policy")[:48]


def _preflight_change(
    control: Any,
    change: PolicyChange,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    gateway = _require_managed(control, change.gateway_id)
    _assert_gateway_ready(gateway)
    expected = change.requested.get("expected_gateway_updated_at")
    _assert_updated_at(expected, gateway.get("updatedAt"), "Gateway")
    engine = None
    if change.operation != "engine_attach":
        attachment, engine = _attached_engine(control, gateway)
        if change.operation != "gateway_mode":
            _assert_shared_for_mutation(
                control,
                attachment["arn"],
                change.requested.get("acknowledged_gateway_ids") or [],
            )
    return gateway, engine


def _execute_engine_attach(
    control: Any,
    iam: Any,
    change: PolicyChange,
    gateway: dict[str, Any],
) -> dict[str, Any]:
    attachment = gateway.get("policyEngineConfiguration") or {}
    engine_id = engine_id_from_arn(attachment.get("arn"))
    replaced_arn = None
    if engine_id:
        engine = policy_api.find_policy_engine(control, engine_id)
        if engine is not None:
            return {
                "adopted": True,
                "gateway": _gateway_policy_snapshot(gateway),
                "engine": _engine_snapshot(engine),
                "mode": attachment.get("mode"),
            }
        # Deleted out-of-band: fall through and replace the stale reference. The
        # create call carries the operation id as clientToken, so a resumed job
        # reuses the Engine it already created instead of orphaning one.
        replaced_arn = attachment.get("arn")
    engine = policy_api.create_policy_engine(
        control,
        name=change.requested["engine_name"],
        description=f"Policy Engine managed from Launchpad for {gateway['name']}",
        client_token=change.id,
    )
    engine = policy_api.wait_policy_engine_active(
        control,
        engine["policyEngineId"],
    )
    preflight = iam_preflight(
        iam,
        role_arn=gateway.get("roleArn"),
        engine_arn=engine["policyEngineArn"],
        gateway_arn=gateway["gatewayArn"],
    )
    if preflight["status"] != "pass":
        raise AppError(
            f"governance.iam_preflight_{preflight['status']}",
            "Gateway role cannot evaluate the new Policy Engine",
            preflight,
            status_code=409,
        )
    requested_mode = change.requested.get("mode") or "LOG_ONLY"
    policy_api.update_gateway_policy_configuration(
        control,
        gateway_id=gateway["gatewayId"],
        engine_arn=engine["policyEngineArn"],
        mode=requested_mode,
    )
    settled = policy_api.wait_gateway_policy_configuration(
        control,
        gateway["gatewayId"],
        engine_arn=engine["policyEngineArn"],
        mode=requested_mode,
    )
    return {
        "adopted": False,
        "gateway": _gateway_policy_snapshot(settled),
        "engine": _engine_snapshot(engine),
        "mode": requested_mode,
        "replaced_engine_arn": replaced_arn,
        "iam_preflight": preflight,
    }


def _execute_policy_create(
    control: Any,
    change: PolicyChange,
    engine: dict[str, Any],
) -> dict[str, Any]:
    created = policy_api.create_policy(
        control,
        engine_id=engine["policyEngineId"],
        name=change.requested["name"],
        statement=change.requested["statement"],
        description=change.requested.get("description"),
        client_token=change.id,
    )
    settled = policy_api.wait_policy_active(
        control,
        engine["policyEngineId"],
        created["policyId"],
    )
    return {"policy": _policy_snapshot(settled)}


def _execute_policy_update(
    control: Any,
    change: PolicyChange,
    engine: dict[str, Any],
) -> dict[str, Any]:
    current = policy_api.get_policy(
        control,
        engine["policyEngineId"],
        change.policy_id,
    )
    expected = change.requested.get("expected_policy_updated_at")
    _assert_updated_at(expected, current.get("updatedAt"), "Policy")
    if change.operation == "policy_candidate_create":
        candidate_name = _resource_name(
            f"{current['name']}_candidate_{change.id[:8]}"
        )
        candidate = policy_api.create_policy(
            control,
            engine_id=engine["policyEngineId"],
            name=candidate_name,
            statement=change.requested["statement"],
            description=change.requested.get("description"),
            client_token=change.id,
        )
        settled = policy_api.wait_policy_active(
            control,
            engine["policyEngineId"],
            candidate["policyId"],
        )
        change.candidate_policy_id = settled["policyId"]
        return {
            "original": _policy_snapshot(current),
            "candidate": _policy_snapshot(settled),
        }
    policy_api.update_policy(
        control,
        engine_id=engine["policyEngineId"],
        policy_id=current["policyId"],
        statement=change.requested["statement"],
        description=change.requested.get("description"),
    )
    settled = policy_api.wait_policy_active(
        control,
        engine["policyEngineId"],
        current["policyId"],
    )
    return {"policy": _policy_snapshot(settled)}


def _execute_policy_delete(
    control: Any,
    change: PolicyChange,
    gateway: dict[str, Any],
    engine: dict[str, Any],
) -> dict[str, Any]:
    try:
        current = policy_api.get_policy(
            control,
            engine["policyEngineId"],
            change.policy_id,
        )
    except control.exceptions.ResourceNotFoundException:
        # idempotent resume: the policy is already gone
        return {"policy": (change.before or {}).get("policy"), "deleted": True}
    _assert_updated_at(
        change.requested.get("expected_policy_updated_at"),
        current.get("updatedAt"),
        "Policy",
    )
    _assert_policy_deletable(gateway, current)
    policy_api.delete_policy(
        control,
        engine_id=engine["policyEngineId"],
        policy_id=current["policyId"],
    )
    policy_api.wait_policy_deleted(
        control,
        engine["policyEngineId"],
        current["policyId"],
    )
    return {"policy": _policy_snapshot(current), "deleted": True}


def _execute_policy_promote(
    control: Any,
    change: PolicyChange,
    gateway: dict[str, Any],
    engine: dict[str, Any],
) -> dict[str, Any]:
    _assert_evidence_or_override(gateway, change.requested)
    candidate_id = change.requested.get("candidate_policy_id")
    original_id = change.requested.get("original_policy_id")
    if not candidate_id or not original_id:
        current = policy_api.get_policy(
            control,
            engine["policyEngineId"],
            change.policy_id,
        )
        _assert_updated_at(
            change.requested.get("expected_policy_updated_at"),
            current.get("updatedAt"),
            "Policy",
        )
        policy_api.update_policy(
            control,
            engine_id=engine["policyEngineId"],
            policy_id=current["policyId"],
            enforcement_mode="ACTIVE",
            guardrail=policy_api.is_guardrail_policy(current),
        )
        settled = policy_api.wait_policy_active(
            control,
            engine["policyEngineId"],
            current["policyId"],
        )
        return {"policy": _policy_snapshot(settled)}

    candidate = policy_api.get_policy(control, engine["policyEngineId"], candidate_id)
    original = policy_api.get_policy(control, engine["policyEngineId"], original_id)
    if candidate.get("enforcementMode") != "ACTIVE":
        policy_api.update_policy(
            control,
            engine_id=engine["policyEngineId"],
            policy_id=candidate_id,
            enforcement_mode="ACTIVE",
            guardrail=policy_api.is_guardrail_policy(candidate),
        )
        candidate = policy_api.wait_policy_active(
            control,
            engine["policyEngineId"],
            candidate_id,
        )
    try:
        if original.get("enforcementMode") != "LOG_ONLY":
            policy_api.update_policy(
                control,
                engine_id=engine["policyEngineId"],
                policy_id=original_id,
                enforcement_mode="LOG_ONLY",
                guardrail=policy_api.is_guardrail_policy(original),
            )
            original = policy_api.wait_policy_active(
                control,
                engine["policyEngineId"],
                original_id,
            )
    except Exception as exc:
        raise PartialOperation(
            f"Candidate is ACTIVE but original could not move to LOG_ONLY: {exc}",
            {
                "candidate": _policy_snapshot(candidate),
                "original": _policy_snapshot(
                    policy_api.get_policy(
                        control,
                        engine["policyEngineId"],
                        original_id,
                    )
                ),
            },
        ) from exc
    return {
        "candidate": _policy_snapshot(candidate),
        "original": _policy_snapshot(original),
    }


def _execute_policy_rollback(
    control: Any,
    change: PolicyChange,
    engine: dict[str, Any],
) -> dict[str, Any]:
    candidate_id = change.requested.get("candidate_policy_id")
    original_id = change.requested.get("original_policy_id")
    if candidate_id and original_id:
        original = policy_api.get_policy(control, engine["policyEngineId"], original_id)
        if original.get("enforcementMode") != "ACTIVE":
            policy_api.update_policy(
                control,
                engine_id=engine["policyEngineId"],
                policy_id=original_id,
                enforcement_mode="ACTIVE",
                guardrail=policy_api.is_guardrail_policy(original),
            )
            original = policy_api.wait_policy_active(
                control,
                engine["policyEngineId"],
                original_id,
            )
        candidate = policy_api.get_policy(
            control,
            engine["policyEngineId"],
            candidate_id,
        )
        if candidate.get("enforcementMode") != "LOG_ONLY":
            policy_api.update_policy(
                control,
                engine_id=engine["policyEngineId"],
                policy_id=candidate_id,
                enforcement_mode="LOG_ONLY",
                guardrail=policy_api.is_guardrail_policy(candidate),
            )
            candidate = policy_api.wait_policy_active(
                control,
                engine["policyEngineId"],
                candidate_id,
            )
        return {
            "original": _policy_snapshot(original),
            "candidate": _policy_snapshot(candidate),
        }
    snapshot = change.requested["snapshot_policy"]
    current = policy_api.get_policy(
        control,
        engine["policyEngineId"],
        change.policy_id,
    )
    _assert_updated_at(
        change.requested.get("expected_policy_updated_at"),
        current.get("updatedAt"),
        "Policy",
    )
    policy_api.update_policy(
        control,
        engine_id=engine["policyEngineId"],
        policy_id=current["policyId"],
        statement=snapshot["statement"],
        enforcement_mode=snapshot["enforcement_mode"],
        # A policy created without a description snapshots as "" (`_policy_snapshot`),
        # which UpdatePolicy rejects (min length 1): send nothing instead.
        description=snapshot.get("description") or None,
    )
    settled = policy_api.wait_policy_active(
        control,
        engine["policyEngineId"],
        current["policyId"],
    )
    return {"policy": _policy_snapshot(settled)}


def _execute_gateway_mode(
    control: Any,
    iam: Any,
    change: PolicyChange,
    gateway: dict[str, Any],
    engine: dict[str, Any],
) -> dict[str, Any]:
    requested_mode = change.requested["mode"]
    if requested_mode == "ENFORCE":
        _assert_evidence_or_override(gateway, change.requested)
    preflight = iam_preflight(
        iam,
        role_arn=gateway.get("roleArn"),
        engine_arn=engine["policyEngineArn"],
        gateway_arn=gateway["gatewayArn"],
    )
    if requested_mode == "ENFORCE" and preflight["status"] != "pass":
        raise AppError(
            f"governance.iam_preflight_{preflight['status']}",
            "Gateway role cannot be verified for Policy evaluation",
            preflight,
            status_code=409,
        )
    current = gateway.get("policyEngineConfiguration") or {}
    if current.get("mode") != requested_mode:
        policy_api.update_gateway_policy_configuration(
            control,
            gateway_id=gateway["gatewayId"],
            engine_arn=engine["policyEngineArn"],
            mode=requested_mode,
        )
        gateway = policy_api.wait_gateway_policy_configuration(
            control,
            gateway["gatewayId"],
            engine_arn=engine["policyEngineArn"],
            mode=requested_mode,
        )
    return {
        "gateway": _gateway_policy_snapshot(gateway),
        "engine": _engine_snapshot(engine),
        "iam_preflight": preflight,
    }


def _failure_detail(exc: Exception) -> dict[str, Any] | None:
    """The service's own reasons for a failed operation, kept structured.

    A policy that settles in ``CREATE_FAILED``/``UPDATE_FAILED`` carries
    ``statusReasons`` (``policy_api.PolicyStateError``); a statement CreatePolicy
    refuses outright comes back as a ``ValidationException`` message. Either is what
    an operator needs to fix the statement, so the editor shows it verbatim.
    """
    if isinstance(exc, policy_api.PolicyStateError):
        return {"status": exc.status, "status_reasons": exc.reasons}
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return {
            "status": str(error.get("Code") or "ClientError"),
            "status_reasons": [str(error.get("Message") or exc)],
        }
    return None


def run_policy_change(
    change_id: str,
    *,
    control: Any | None = None,
    iam: Any | None = None,
) -> None:
    db = SessionLocal()
    try:
        change = db.get(PolicyChange, change_id)
        if change is None or change.status not in ("pending", "running"):
            return
        # Clients come from the workspace the operation was queued in, rebuilt
        # from the row: the FastAPI background task outlives the request, and a
        # process restart replays this through reconcile_policy_changes.
        workspace = context_for_workspace(change.workspace_id)
        control = control or control_client(workspace)
        iam = iam or iam_client(workspace)
        change.status = "running"
        change.started_at = change.started_at or datetime.now(UTC)
        db.commit()
        try:
            gateway, engine = _preflight_change(control, change)
            if change.operation == "engine_attach":
                after = _execute_engine_attach(control, iam, change, gateway)
            elif change.operation == "policy_create":
                after = _execute_policy_create(control, change, engine)
            elif change.operation in ("policy_update", "policy_candidate_create"):
                after = _execute_policy_update(control, change, engine)
            elif change.operation == "policy_delete":
                after = _execute_policy_delete(control, change, gateway, engine)
            elif change.operation == "policy_promote":
                after = _execute_policy_promote(control, change, gateway, engine)
            elif change.operation == "policy_rollback":
                after = _execute_policy_rollback(control, change, engine)
            elif change.operation == "gateway_mode":
                after = _execute_gateway_mode(control, iam, change, gateway, engine)
            else:
                raise RuntimeError(f"unknown Policy operation {change.operation}")
            change.after = json_snapshot(after)
            change.status = "succeeded"
        except PartialOperation as exc:
            change.after = json_snapshot(exc.after)
            change.status = "partial"
            change.error = str(exc)[:2000]
        except Exception as exc:
            change.status = "failed"
            change.error = f"{type(exc).__name__}: {exc}"[:2000]
            failure = _failure_detail(exc)
            if failure:
                change.after = json_snapshot({"failure": failure})
        change.completed_at = datetime.now(UTC)
        db.commit()
        invalidate_gateway_cache()
    finally:
        db.close()


def start_generation(
    db: Session,
    control: Any,
    workspace: WorkspaceContext,
    gateway_id: str,
    request: Any,
) -> dict[str, Any]:
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    _assert_updated_at(
        request.expected_gateway_updated_at,
        gateway.get("updatedAt"),
        "Gateway",
    )
    attachment, engine = _attached_engine(control, gateway)
    _assert_shared_for_mutation(
        control,
        attachment["arn"],
        request.acknowledged_gateway_ids,
    )
    change = _new_change(
        db,
        workspace_id=workspace.id,
        gateway=gateway,
        engine=engine,
        operation="policy_generation",
        before={
            "gateway": _gateway_policy_snapshot(gateway),
            "engine": _engine_snapshot(engine),
        },
        requested=request.model_dump(mode="json"),
        override_reason=request.override_reason,
    )
    change.status = "running"
    change.started_at = datetime.now(UTC)
    db.commit()
    try:
        generation = policy_api.start_policy_generation(
            control,
            engine_id=engine["policyEngineId"],
            gateway_arn=gateway["gatewayArn"],
            name=request.name,
            text=request.text,
            client_token=change.id,
        )
        change.after = json_snapshot(
            {
                "generation_id": generation.get("policyGenerationId"),
                "status": generation.get("status"),
            }
        )
        change.status = "succeeded"
        return {
            "id": generation.get("policyGenerationId"),
            "status": generation.get("status"),
            "status_reasons": generation.get("statusReasons") or [],
            "findings": generation.get("findings"),
            "assets": [],
            "operation": _change_out(change),
        }
    except Exception as exc:
        change.status = "failed"
        change.error = f"{type(exc).__name__}: {exc}"[:2000]
        raise
    finally:
        change.completed_at = datetime.now(UTC)
        db.commit()


def generation_view(
    control: Any,
    gateway_id: str,
    generation_id: str,
) -> dict[str, Any]:
    gateway = _require_gateway(control, gateway_id)
    _, engine = _attached_engine(control, gateway)
    generation = policy_api.get_policy_generation(
        control,
        engine["policyEngineId"],
        generation_id,
    )
    assets = []
    if generation.get("status") == "GENERATED":
        assets = policy_api.list_policy_generation_assets(
            control,
            engine["policyEngineId"],
            generation_id,
        )
    return {
        "id": generation.get("policyGenerationId"),
        "status": generation.get("status"),
        "status_reasons": generation.get("statusReasons") or [],
        "findings": generation.get("findings"),
        "assets": [
            {
                "id": asset.get("policyGenerationAssetId"),
                "statement": _statement(asset),
                "findings": asset.get("findings"),
                "raw_text_fragment": asset.get("rawTextFragment"),
            }
            for asset in assets
        ],
    }


def reconcile_policy_changes(control: Any | None = None) -> list[str]:
    """Reconcile interrupted operations without replaying AWS mutations.

    Rows are grouped by workspace so each group is reconciled against its own
    account/region — one ambient client would check every operation against the
    hub's environment and mark foreign ones interrupted. ``control``, when given,
    overrides that for tests.
    """
    db = SessionLocal()
    reconciled: list[str] = []
    try:
        rows = (
            db.query(PolicyChange)
            .filter(PolicyChange.status.in_(("pending", "running")))
            .all()
        )
        if not rows:
            return reconciled
        clients: dict[str, Any] = {}
        for change in rows:
            try:
                if control is not None:
                    change_control = control
                else:
                    ws_id = change.workspace_id or DEFAULT_WORKSPACE_ID
                    if ws_id not in clients:
                        clients[ws_id] = control_client(context_for_workspace(ws_id))
                    change_control = clients[ws_id]
                if _change_matches_live(change_control, change):
                    change.status = "succeeded"
                elif _change_is_conservative_partial(change_control, change):
                    change.status = "partial"
                else:
                    change.status = "interrupted"
            except Exception as exc:
                change.status = "interrupted"
                change.error = f"reconciliation failed: {type(exc).__name__}: {exc}"[:2000]
            change.completed_at = datetime.now(UTC)
            reconciled.append(change.id)
        db.commit()
        return reconciled
    finally:
        db.close()


def _change_matches_live(control: Any, change: PolicyChange) -> bool:
    gateway = policy_api.get_gateway(control, change.gateway_id)
    if change.operation == "gateway_mode":
        return (gateway.get("policyEngineConfiguration") or {}).get("mode") == (
            change.requested.get("mode")
        )
    after = change.after or {}
    policy_snapshot = after.get("policy")
    if policy_snapshot and policy_snapshot.get("id"):
        engine_id = change.engine_id or engine_id_from_arn(change.engine_arn)
        live = policy_api.get_policy(control, engine_id, policy_snapshot["id"])
        return (
            _statement(live) == policy_snapshot.get("statement")
            and live.get("enforcementMode") == policy_snapshot.get("enforcement_mode")
        )
    if change.operation == "engine_attach" and change.engine_arn:
        return (gateway.get("policyEngineConfiguration") or {}).get("arn") == (
            change.engine_arn
        )
    return False


def _change_is_conservative_partial(control: Any, change: PolicyChange) -> bool:
    candidate_id = change.candidate_policy_id or change.requested.get(
        "candidate_policy_id"
    )
    original_id = change.policy_id or change.requested.get("original_policy_id")
    engine_id = change.engine_id or engine_id_from_arn(change.engine_arn)
    if change.operation != "policy_promote" or not all(
        (candidate_id, original_id, engine_id)
    ):
        return False
    candidate = policy_api.get_policy(control, engine_id, candidate_id)
    original = policy_api.get_policy(control, engine_id, original_id)
    return (
        candidate.get("enforcementMode") == "ACTIVE"
        and original.get("enforcementMode") == "ACTIVE"
    )


# ---- Cedar scaffold for hosted MCP servers and console tool targets (projects §15.7) ----
#
# Two policies per target, named from it so a re-run finds and updates its own:
# `lp_mcp_<target>_unreviewed` forbids every tool of a list nobody approved yet (no
# `unless`: a forbid overrides any permit), and `lp_mcp_<target>_project` permits the
# approved tools — to every OAuth principal while the workspace holds one project, else
# to members of the owning project (`cognito:groups` carries `lp-project-<pid>`, §10.6;
# the per-project M2M client joins the condition with R10-gw). They are created while the
# Gateway runs LOG_ONLY, so the decision log shows what ENFORCE would refuse before the
# mode switch, which goes through the same `gateway_mode` operation as the Governance page.

MCP_POLICY_PREFIX = "lp_mcp_"
_MCP_POLICY_SUFFIXES = {"unreviewed": "_unreviewed", "project": "_project"}


def mcp_policy_names(target_name: str) -> dict[str, str]:
    slug = re.sub(r"[^A-Za-z0-9_]", "_", target_name)
    room = 48 - len(MCP_POLICY_PREFIX) - max(len(s) for s in _MCP_POLICY_SUFFIXES.values())
    return {
        role: f"{MCP_POLICY_PREFIX}{slug[:room]}{suffix}"
        for role, suffix in _MCP_POLICY_SUFFIXES.items()
    }


def _cedar_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _cedar_principal(gateway: dict[str, Any]) -> str:
    return (
        "AgentCore::IamEntity" if gateway.get("authorizerType") == "AWS_IAM"
        else "AgentCore::OAuthUser"
    )


def _cedar_actions(target_name: str, tools: list[str]) -> str:
    actions = [
        f'AgentCore::Action::"{_cedar_string(f"{target_name}___{tool}")}"'
        for tool in sorted(set(tools))
    ]
    if len(actions) == 1:
        return f"action == {actions[0]}"
    return "action in [" + ", ".join(actions) + "]"


def mcp_unreviewed_statement(
    gateway: dict[str, Any], target_name: str, tools: list[str]
) -> str:
    return (
        "forbid(\n"
        f"  principal is {_cedar_principal(gateway)},\n"
        f"  {_cedar_actions(target_name, tools)},\n"
        f'  resource == AgentCore::Gateway::"{_cedar_string(gateway["gatewayArn"])}"\n'
        ");"
    )


def mcp_project_statement(
    gateway: dict[str, Any], target_name: str, tools: list[str], *, project_id: str | None,
    client_id: str | None = None, scope: str | None = None,
) -> str:
    head = (
        "permit(\n"
        f"  principal is {_cedar_principal(gateway)},\n"
        f"  {_cedar_actions(target_name, tools)},\n"
        f'  resource == AgentCore::Gateway::"{_cedar_string(gateway["gatewayArn"])}"\n'
        ")"
    )
    if project_id is None:
        return head + ";"
    if client_id is None and scope is None:
        # a shared project: its agents hold the workspace M2M token, so only the
        # members' user tokens carry the project (today's shape)
        group = f"*lp-project-{_cedar_string(project_id)}*"
        return (
            head + " when {\n"
            '  principal.hasTag("cognito:groups") &&\n'
            f'  principal.getTag("cognito:groups") like "{group}"\n'
            "};"
        )
    condition = project_principal_condition(project_id, client_id=client_id, scope=scope)
    return head + " when {\n" + condition + "\n};"


def mcp_scaffold_plan(
    control: Any,
    gateway_id: str,
    *,
    target_name: str,
    approved_tools: list[str] | None,
    open_tools: list[str] | None,
    project_id: str | None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """What the scaffold would change on the Gateway's engine (no writes).

    ``open_tools`` is the list of an open review (forbidden until decided), else None
    (the forbid is removed); ``approved_tools`` the approved list (permitted), else None.
    With ``workspace_id`` an isolated project's M2M client / scope joins the permit
    (§10.6, `project_gateway.project_principal`). Steps are ``create`` / ``update`` /
    ``delete`` / ``keep`` per policy name."""
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    attachment, engine = _attached_engine(control, gateway)
    names = mcp_policy_names(target_name)
    principal: dict[str, str] = {}
    if project_id is not None and workspace_id is not None:
        from app.services import project_gateway

        principal = project_gateway.project_principal(project_id, workspace_id) or {}
    wanted = {
        names["unreviewed"]: (
            mcp_unreviewed_statement(gateway, target_name, open_tools) if open_tools else None
        ),
        names["project"]: (
            mcp_project_statement(gateway, target_name, approved_tools, project_id=project_id,
                                  client_id=principal.get("client_id"),
                                  scope=principal.get("scope"))
            if approved_tools else None
        ),
    }
    steps = policy_steps(control, engine["policyEngineId"], wanted)
    return {
        "gateway_id": gateway_id,
        "gateway_name": gateway.get("name"),
        "engine_id": engine.get("policyEngineId"),
        "mode": attachment.get("mode"),
        "steps": steps,
    }


def apply_mcp_scaffold(
    workspace: WorkspaceContext,
    gateway_id: str,
    steps: list[dict[str, Any]],
    *,
    target_name: str,
    acknowledged_gateway_ids: list[str],
    mode: dict[str, Any] | None = None,
    evidence_count: int = 0,
    control: Any | None = None,
    iam: Any | None = None,
    description: str | None = None,
) -> list[dict[str, Any]]:
    """Run the plan one governance operation at a time (the Gateway holds one in-flight
    operation), each queued and audited exactly like a Governance-page change, then the
    optional mode switch (``{mode, confirmation_name, override_reason}``). Stops at the
    first failed step. Returns ``[{name, action, operation_id, status, error}]``."""
    from app.schemas.governance import (
        GatewayModeRequest,
        PolicyCreateRequest,
        PolicyDeleteRequest,
        PolicyUpdateRequest,
    )

    control = control or control_client(workspace)
    iam = iam or iam_client(workspace)
    description = description or (
        f"Launchpad tool review scaffold for {target_name} (projects §15.7)"
    )
    out: list[dict[str, Any]] = []
    todo = [s for s in steps if s.get("action") != "keep"]
    if mode is not None:
        todo.append({"name": "gateway_mode", "action": "mode"})
    for step in todo:
        db = SessionLocal()
        try:
            gateway = _require_gateway(control, gateway_id)
            envelope = {
                "expected_gateway_updated_at": gateway.get("updatedAt"),
                "acknowledged_gateway_ids": acknowledged_gateway_ids,
            }
            action = step["action"]
            if action == "create":
                queued = queue_policy_create(db, control, workspace, gateway_id,
                                             PolicyCreateRequest(
                                                 **envelope, name=step["name"],
                                                 statement=step["statement"],
                                                 description=description,
                                                 authorization_model="custom"))
            elif action in ("update", "delete"):
                _, engine = _attached_engine(control, gateway)
                detail = policy_api.get_policy(control, engine["policyEngineId"],
                                               step["policy_id"])
                envelope["expected_policy_updated_at"] = detail.get("updatedAt")
                if action == "update":
                    queued = queue_policy_update(
                        db, control, workspace, gateway_id, step["policy_id"],
                        PolicyUpdateRequest(**envelope, statement=step["statement"],
                                            description=description))
                else:
                    queued = queue_policy_delete(db, control, workspace, gateway_id,
                                                 step["policy_id"],
                                                 PolicyDeleteRequest(**envelope))
            else:
                queued = queue_gateway_mode(
                    db, control, workspace, iam, gateway_id,
                    GatewayModeRequest(**envelope, **(mode or {})),
                    evidence_count=evidence_count,
                )
        except AppError as exc:
            out.append({"name": step["name"], "action": step["action"], "operation_id": None,
                        "status": "failed", "error": f"{exc.code}: {exc.message}"})
            return out
        finally:
            db.close()
        run_policy_change(queued["id"], control=control, iam=iam)
        db = SessionLocal()
        try:
            change = db.get(PolicyChange, queued["id"])
            status = change.status if change is not None else "failed"
            error = change.error if change is not None else "operation vanished"
        finally:
            db.close()
        out.append({"name": step["name"], "action": step["action"],
                    "operation_id": queued["id"], "status": status, "error": error})
        if status != "succeeded":
            return out
    return out


def policy_steps(
    control: Any, engine_id: str, wanted: dict[str, str | None]
) -> list[dict[str, Any]]:
    """The steps that make the engine's policies named in ``wanted`` match it: a
    statement creates / updates / keeps its policy, ``None`` deletes a live one."""
    existing: dict[str, dict[str, Any]] = {}
    for summary in policy_api.list_policies(control, engine_id):
        if summary.get("name") in wanted:
            existing[summary["name"]] = policy_api.get_policy(
                control, engine_id, summary["policyId"]
            )
    steps: list[dict[str, Any]] = []
    for name, statement in wanted.items():
        live = existing.get(name)
        if statement is None:
            if live is not None:
                steps.append({"name": name, "action": "delete", "policy_id": live["policyId"]})
            continue
        if live is None:
            steps.append({"name": name, "action": "create", "statement": statement})
        elif _statement(live) != statement:
            steps.append({"name": name, "action": "update", "statement": statement,
                          "policy_id": live["policyId"]})
        else:
            steps.append({"name": name, "action": "keep", "policy_id": live["policyId"]})
    return steps


# ---- per-project gateway authorization (projects §10.6, R10-gw) ----
#
# One forbid per (isolated project, target the project owns), `lp_proj_<pid>_<target>`,
# the payout rule's shape: every principal is refused the target's tools *unless* it
# carries the project — the project's M2M client (an agent of the project), its
# `project.<pid>` scope (the same agent, should `client_id` not surface as a tag), or
# the `lp-project-<pid>` group (a member's user token, `policy_identity`). The baseline
# permit stays as it is, so nothing outside the project's targets changes.
#
# TO VERIFY live: that the gateway surfaces `client_id` and `scope` as principal tags
# the way `cognito:groups` is (samples/policies/payout_admin_only.cedar), and how a
# list claim is rendered in the tag. The condition therefore names all three and
# matches a scope / group as a whole token (end of value or followed by a delimiter)
# rather than `*lp-project-a*`, which would also admit project `a-b`.

PROJECT_POLICY_PREFIX = "lp_proj_"
_POLICY_NAME_MAX = 48
# what may follow a token inside a rendered list claim: space-separated scopes,
# a comma- or JSON-joined group list
_TOKEN_DELIMITERS = (" ", ",", '"', "]")


def project_policy_name(project_id: str, target_name: str) -> str:
    """`lp_proj_<pid>_<target>`, ≤ 48 characters (POLICY_NAME_PATTERN); a long target
    name is cut and suffixed with a digest so two never share a name."""
    pid = re.sub(r"[^A-Za-z0-9_]", "_", project_id)
    target = re.sub(r"[^A-Za-z0-9_]", "_", target_name)
    name = f"{PROJECT_POLICY_PREFIX}{pid}_{target}"
    if len(name) <= _POLICY_NAME_MAX:
        return name
    import hashlib

    digest = hashlib.sha256(target_name.encode()).hexdigest()[:7]
    room = _POLICY_NAME_MAX - len(PROJECT_POLICY_PREFIX) - len(pid) - len(digest) - 2
    head = f"{target[:room]}_" if room > 0 else ""
    return f"{PROJECT_POLICY_PREFIX}{pid}_{head}{digest}"


def _token_test(tag: str, token: str) -> str:
    """`principal.getTag(tag)` holds `token` as a whole list element."""
    value = _cedar_string(token)
    tests = [f'principal.getTag("{tag}") == "{value}"',
             f'principal.getTag("{tag}") like "*{value}"']
    tests += [f'principal.getTag("{tag}") like "*{value}{_cedar_string(d)}*"'
              for d in _TOKEN_DELIMITERS]
    return f'(principal.hasTag("{tag}") && (' + " || ".join(tests) + "))"


def project_principal_condition(
    project_id: str, *, client_id: str | None = None, scope: str | None = None,
) -> str:
    """The Cedar expression "the principal belongs to the project"."""
    from app.services.project_isolation import resource_names

    parts = []
    if client_id:
        parts.append(f'(principal.hasTag("client_id") && '
                     f'principal.getTag("client_id") == "{_cedar_string(client_id)}")')
    if scope:
        parts.append(_token_test("scope", scope))
    parts.append(_token_test("cognito:groups", resource_names(project_id).cognito_group))
    return "  " + " ||\n  ".join(parts)


def project_forbid_statement(
    gateway: dict[str, Any], target_name: str, tools: list[str], *, project_id: str,
    client_id: str | None, scope: str | None,
) -> str:
    """§10.6-4: the target's tools are refused to every principal outside the project."""
    return (
        "forbid(\n"
        f"  principal is {_cedar_principal(gateway)},\n"
        f"  {_cedar_actions(target_name, tools)},\n"
        f'  resource == AgentCore::Gateway::"{_cedar_string(gateway["gatewayArn"])}"\n'
        ") unless {\n"
        + project_principal_condition(project_id, client_id=client_id, scope=scope)
        + "\n};"
    )


def gateway_enforcement(gateway: dict[str, Any]) -> tuple[str, str]:
    """(attached engine ARN, mode) of a GetGateway response; ("", "") when none."""
    attachment = gateway.get("policyEngineConfiguration") or {}
    return str(attachment.get("arn") or ""), str(attachment.get("mode") or "")


def engine_gateway_ids(control: Any, engine_arn: str) -> list[str]:
    """Every gateway attached to the engine — the acknowledgement a policy change on a
    shared engine needs (`_assert_shared_for_mutation`)."""
    impact = _engine_impact(_all_mcp_gateway_details(control)).get(engine_arn, [])
    return [gateway["id"] for gateway in impact]


def project_cedar_plan(
    control: Any, gateway_id: str, wanted: dict[str, str | None],
) -> dict[str, Any]:
    """The steps that bring one project's `lp_proj_*` policies to ``wanted`` on the
    gateway's engine (no writes), for `apply_mcp_scaffold`."""
    gateway = _require_managed(control, gateway_id)
    _assert_gateway_ready(gateway)
    attachment, engine = _attached_engine(control, gateway)
    return {
        "gateway_id": gateway_id,
        "engine_id": engine.get("policyEngineId"),
        "engine_arn": attachment.get("arn"),
        "mode": attachment.get("mode"),
        "steps": policy_steps(control, engine["policyEngineId"], wanted),
        "acknowledged_gateway_ids": engine_gateway_ids(control, attachment["arn"]),
    }
