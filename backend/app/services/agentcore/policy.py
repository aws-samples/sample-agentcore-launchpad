"""AgentCore Gateway and Policy control-plane wrappers.

The Policy and Gateway APIs are preview surfaces. This module owns their
request/response shapes so product services can work with stable primitives and
tests can inject plain client stubs.
"""

import re
import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError

GATEWAY_FAILURES = {"FAILED", "UPDATE_UNSUCCESSFUL"}
POLICY_FAILURES = {"CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED"}
POLICY_ENGINE_FAILURES = POLICY_FAILURES
GENERATION_FAILURES = {"GENERATE_FAILED", "DELETE_FAILED"}

MANAGED_TAG = "agentcore-launchpad:managed"
MANAGED_BY_TAG = "agentcore-launchpad:managed-by"
MANAGED_TAGS = {
    MANAGED_TAG: "true",
    MANAGED_BY_TAG: "agentcore-launchpad",
}
_CLIENT_TOKEN_MIN_LENGTH = 33


def _client_token(value: str) -> str:
    if len(value) >= _CLIENT_TOKEN_MIN_LENGTH:
        return value
    return f"launchpad-{value}"

_GATEWAY_UPDATE_FIELDS = (
    "description",
    "protocolType",
    "protocolConfiguration",
    "authorizerConfiguration",
    "kmsKeyArn",
    "customTransformConfiguration",
    "interceptorConfigurations",
    "exceptionLevel",
    "wafConfiguration",
    # UpdateGateway resets every omitted optional field, so a gateway given a custom
    # domain or an IAM-for-Agents workload identity template (re:Invent 2026,
    # preview) would silently lose it on Launchpad's next update. Echoing the
    # template needs iam:PassWorkloadIdentityTemplate — a loud AccessDenied beats a
    # silently stripped identity.
    "domainOverride",
    "workloadIdentityTemplateArn",
)


def _paginate(
    client: Any,
    operation: str,
    result_key: str,
    *,
    max_results: int = 100,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token: str | None = None
    method = getattr(client, operation)
    while True:
        params = {**kwargs, "maxResults": max_results}
        if token:
            params["nextToken"] = token
        response = method(**params)
        items.extend(response.get(result_key) or [])
        token = response.get("nextToken")
        if not token:
            return items


def list_gateways(client: Any) -> list[dict[str, Any]]:
    return _paginate(client, "list_gateways", "items")


def get_gateway(client: Any, gateway_id: str) -> dict[str, Any]:
    return client.get_gateway(gatewayIdentifier=gateway_id)


def list_gateway_targets(client: Any, gateway_id: str) -> list[dict[str, Any]]:
    return _paginate(
        client,
        "list_gateway_targets",
        "items",
        gatewayIdentifier=gateway_id,
    )


def get_gateway_target(
    client: Any,
    gateway_id: str,
    target_id: str,
) -> dict[str, Any]:
    return client.get_gateway_target(
        gatewayIdentifier=gateway_id,
        targetId=target_id,
    )


def list_gateway_target_details(client: Any, gateway_id: str) -> list[dict[str, Any]]:
    return [
        get_gateway_target(client, gateway_id, summary["targetId"])
        for summary in list_gateway_targets(client, gateway_id)
    ]


def synchronize_gateway_target(client: Any, gateway_id: str, target_id: str) -> dict[str, Any]:
    """SynchronizeGatewayTargets for exactly one target.

    The API takes ``targetIdList`` (fixed length 1 in the pinned model) and answers
    ``202 {targets: [GatewayTarget]}``; the caller gets that single target back.
    Pending-auth and static-``mcpToolSchema`` targets are refused by the service
    with ``ConflictException`` — the governance layer gates those before calling.
    """
    response = client.synchronize_gateway_targets(
        gatewayIdentifier=gateway_id,
        targetIdList=[target_id],
    )
    targets = response.get("targets") or []
    return targets[0] if targets else {}


def list_gateway_rate_limits(client: Any, gateway_id: str) -> list[dict[str, Any]]:
    """Every rate limit on a Gateway, following ``nextToken`` to the end."""
    return _paginate(
        client,
        "list_gateway_rate_limits",
        "rateLimits",
        gatewayIdentifier=gateway_id,
    )


def get_gateway_rate_limit(client: Any, gateway_id: str, rate_limit_id: str) -> dict[str, Any]:
    return client.get_gateway_rate_limit(
        gatewayIdentifier=gateway_id,
        rateLimitId=rate_limit_id,
    )


def create_gateway_rate_limit(
    client: Any,
    *,
    gateway_id: str,
    dimension_keys: list[str],
    entries: list[dict[str, Any]],
    description: str | None = None,
    client_token: str | None = None,
) -> dict[str, Any]:
    """CreateGatewayRateLimit with exactly the validated payload.

    ``dimensionKeys`` are fixed for the lifetime of the rate limit; only
    ``entries`` and ``description`` can change afterwards. The service raises
    ``ConflictException`` when the Gateway already has a rate limit with the same
    dimension-key set, or while the Gateway is busy.
    """
    params: dict[str, Any] = {
        "gatewayIdentifier": gateway_id,
        "dimensionKeys": list(dimension_keys),
        "entries": entries,
    }
    if description is not None:
        params["description"] = description
    if client_token:
        params["clientToken"] = _client_token(client_token)
    return client.create_gateway_rate_limit(**params)


def update_gateway_rate_limit(
    client: Any,
    *,
    gateway_id: str,
    rate_limit_id: str,
    entries: list[dict[str, Any]],
    description: str | None = None,
) -> dict[str, Any]:
    """UpdateGatewayRateLimit — ``entries`` use replace semantics."""
    params: dict[str, Any] = {
        "gatewayIdentifier": gateway_id,
        "rateLimitId": rate_limit_id,
        "entries": entries,
    }
    if description is not None:
        params["description"] = description
    return client.update_gateway_rate_limit(**params)


def delete_gateway_rate_limit(
    client: Any, *, gateway_id: str, rate_limit_id: str
) -> dict[str, Any]:
    return client.delete_gateway_rate_limit(
        gatewayIdentifier=gateway_id,
        rateLimitId=rate_limit_id,
    )


def list_tags(client: Any, resource_arn: str) -> dict[str, str]:
    """Tags on a resource; ``{}`` when the service refuses to read tags for its ARN.

    AWS-created Gateways such as ``<account>-default-v1`` lack the ``-<10 chars>`` id
    suffix the tagging API validates, so ``ListTagsForResource`` answers
    ``BadRequestException: Invalid input resource arn`` for them. Such a Gateway
    carries no Launchpad tag by construction (it cannot be tagged either), so it reads
    as unmanaged instead of failing the whole listing.
    """
    try:
        response = client.list_tags_for_resource(resourceArn=resource_arn)
    except ClientError as exc:
        error = exc.response.get("Error", {})
        if error.get("Code") == "BadRequestException" and "resource arn" in str(
            error.get("Message", "")
        ):
            return {}
        raise
    return dict(response.get("tags") or {})


def tag_managed(client: Any, resource_arn: str) -> None:
    client.tag_resource(resourceArn=resource_arn, tags=MANAGED_TAGS)


def untag_managed(client: Any, resource_arn: str) -> None:
    client.untag_resource(resourceArn=resource_arn, tagKeys=list(MANAGED_TAGS))


def is_managed(tags: dict[str, str]) -> bool:
    return (
        tags.get(MANAGED_TAG) == "true"
        and tags.get(MANAGED_BY_TAG) == "agentcore-launchpad"
    )


def list_policy_engines(client: Any) -> list[dict[str, Any]]:
    return _paginate(client, "list_policy_engines", "policyEngines")


def get_policy_engine(client: Any, engine_id: str) -> dict[str, Any]:
    return client.get_policy_engine(policyEngineId=engine_id)


def find_policy_engine(client: Any, engine_id: str) -> dict[str, Any] | None:
    """Return the Engine, or None when it no longer exists.

    A Gateway keeps `policyEngineConfiguration.arn` after the Engine behind it is
    deleted out-of-band, so callers that only reference an Engine must tolerate
    the absence instead of propagating the SDK error.
    """
    try:
        return get_policy_engine(client, engine_id)
    except client.exceptions.ResourceNotFoundException:
        return None


def create_policy_engine(
    client: Any,
    *,
    name: str,
    description: str | None = None,
    client_token: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"name": name, "tags": MANAGED_TAGS}
    if description:
        params["description"] = description
    if client_token:
        params["clientToken"] = _client_token(client_token)
    return client.create_policy_engine(**params)


BUILTIN_GUARDRAIL_PROVIDER = "BedrockGuardrails"


def policy_engine_providers(engine: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``policyInformationProviderConfiguration`` from a GetPolicyEngine response.

    Keyed by provider ID; always includes the built-in ``BedrockGuardrails`` on a
    current engine. A provider whose registration failed stays in the map (with its
    capabilities) while the engine is ``UPDATE_FAILED`` — measured live 2026-12-02.
    """
    return dict(engine.get("policyInformationProviderConfiguration") or {})


def register_guardrail_provider(
    client: Any,
    *,
    engine_id: str,
    provider_id: str,
    credential_provider_arn: str | None = None,
    url: str | None = None,
    reset_url: bool = False,
) -> dict[str, Any]:
    """UpdatePolicyEngine for one third-party provider (add or change).

    The update shape wraps the fields in ``providerConfiguration`` and ``url`` is an
    ``{"optionalValue": …}`` object; omitted fields keep their value, and an empty
    ``url`` object (``reset_url``) returns a provider to its default URL. Registering
    a provider that is not on the engine yet needs ``credentialProvider``. The
    service verifies the key with a test request: a rejected key leaves the engine
    ``UPDATE_FAILED`` with ``statusReasons`` naming the provider.
    """
    configuration: dict[str, Any] = {}
    if credential_provider_arn:
        configuration["credentialProvider"] = {"apiKey": {"arn": credential_provider_arn}}
    if url:
        configuration["url"] = {"optionalValue": url}
    elif reset_url:
        configuration["url"] = {}
    return client.update_policy_engine(
        policyEngineId=engine_id,
        policyInformationProviderConfiguration={
            provider_id: {"providerConfiguration": configuration}
        },
    )


def remove_guardrail_provider(client: Any, *, engine_id: str, provider_id: str) -> dict[str, Any]:
    """An empty entry removes the provider. AWS refuses (``ConflictException``) while a
    policy of the engine still calls the provider's checks."""
    return client.update_policy_engine(
        policyEngineId=engine_id,
        policyInformationProviderConfiguration={provider_id: {}},
    )


def wait_policy_engine_settled(
    client: Any,
    engine_id: str,
    *,
    timeout_s: int = 180,
    interval_s: int = 3,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait until the engine leaves ``UPDATING``/``CREATING`` and return it as-is.

    Unlike ``wait_policy_engine_active`` this does not raise on ``UPDATE_FAILED``:
    a provider registration that the vendor rejected is an outcome the caller
    reports (with ``statusReasons``), not an exception.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        detail = get_policy_engine(client, engine_id)
        if str(detail.get("status") or "") not in ("UPDATING", "CREATING"):
            return detail
        if time.monotonic() > deadline:
            raise TimeoutError(f"policy engine {engine_id} still {detail.get('status')}")
        sleeper(interval_s)


def find_api_key_provider(client: Any, name: str) -> dict[str, Any] | None:
    try:
        return client.get_api_key_credential_provider(name=name)
    except client.exceptions.ResourceNotFoundException:
        return None


def put_api_key_provider(
    client: Any, *, name: str, api_key: str, tags: dict[str, str] | None = None
) -> str:
    """Create or rotate the AgentCore Identity API key credential provider; its ARN.

    The key goes to AgentCore Identity (backed by Secrets Manager) and nowhere else —
    callers must never log or journal it.
    """
    existing = find_api_key_provider(client, name)
    if existing is not None:
        client.update_api_key_credential_provider(name=name, apiKey=api_key)
        return str(existing["credentialProviderArn"])
    params: dict[str, Any] = {"name": name, "apiKey": api_key}
    if tags:
        params["tags"] = tags
    created = client.create_api_key_credential_provider(**params)
    return str(created["credentialProviderArn"])


def delete_api_key_provider(client: Any, name: str) -> bool:
    try:
        client.delete_api_key_credential_provider(name=name)
    except client.exceptions.ResourceNotFoundException:
        return False
    return True


def list_policies(client: Any, engine_id: str) -> list[dict[str, Any]]:
    return _paginate(
        client,
        "list_policies",
        "policies",
        policyEngineId=engine_id,
    )


def get_policy(client: Any, engine_id: str, policy_id: str) -> dict[str, Any]:
    return client.get_policy(policyEngineId=engine_id, policyId=policy_id)


GUARDRAIL_EFFECTS = ("suppressOutput", "interruptOutput", "redactOutput", "redactInput")
_GUARDRAIL_RE = re.compile(
    r"\bwhen\s+guardrails\s*\{|(?:^|[;\s)])(?:" + "|".join(GUARDRAIL_EFFECTS) + r")\s*\(",
)
_TEMPORAL_RE = re.compile(r"\b(?:when|unless)\s+temporal\s*\{")
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")


def _code(statement: str) -> str:
    return _LINE_COMMENT_RE.sub("", statement or "")


def is_guardrail_statement(statement: str) -> bool:
    """A ``when guardrails {…}`` condition or a guardrail-only effect."""
    return bool(_GUARDRAIL_RE.search(_code(statement)))


def is_dogwood_statement(statement: str) -> bool:
    """Guardrail or temporal syntax — anything plain Cedar cannot parse."""
    code = _code(statement)
    return bool(_GUARDRAIL_RE.search(code) or _TEMPORAL_RE.search(code))


def is_guardrail_policy(detail: dict[str, Any]) -> bool:
    definition = detail.get("definition") or {}
    statement = (definition.get("policy") or definition.get("cedar") or {}).get("statement") or ""
    return is_guardrail_statement(statement)


def policy_definition(statement: str, *, guardrail: bool = False) -> dict[str, Any]:
    """The ``PolicyDefinition`` union member for a statement.

    A guardrail statement (``when guardrails {…}`` or one of the output/redaction
    effects) is Dogwood, not plain Cedar: the ``cedar`` member rejects it with
    ``unexpected token `guardrails``` (measured live 2026-12-02), so it goes in the
    ``policy`` member, which accepts Cedar, temporal and guardrail statements.
    """
    dogwood = guardrail or is_dogwood_statement(statement)
    return {"policy" if dogwood else "cedar": {"statement": statement}}


def validation_mode(*, guardrail: bool = False) -> str:
    """Guardrail statements are submitted with ``IGNORE_ALL_FINDINGS``.

    The service's semantic analysis reports findings on correct guardrail
    statements (the Policy authoring guidance requires this mode for them); parse,
    schema and capability errors are still raised as ``ValidationException``. The
    setting suppresses findings on that statement only and authorizes nothing.
    """
    return "IGNORE_ALL_FINDINGS" if guardrail else "FAIL_ON_ANY_FINDINGS"


def create_policy(
    client: Any,
    *,
    engine_id: str,
    name: str,
    statement: str,
    description: str | None = None,
    client_token: str | None = None,
    guardrail: bool | None = None,
) -> dict[str, Any]:
    if guardrail is None:
        guardrail = is_guardrail_statement(statement)
    params: dict[str, Any] = {
        "policyEngineId": engine_id,
        "name": name,
        "definition": policy_definition(statement, guardrail=guardrail),
        "validationMode": validation_mode(guardrail=guardrail),
        "enforcementMode": "LOG_ONLY",
    }
    if description:
        params["description"] = description
    if client_token:
        params["clientToken"] = _client_token(client_token)
    return client.create_policy(**params)


def update_policy(
    client: Any,
    *,
    engine_id: str,
    policy_id: str,
    statement: str | None = None,
    enforcement_mode: str | None = None,
    description: str | None = None,
    guardrail: bool | None = None,
) -> dict[str, Any]:
    """UpdatePolicy. ``guardrail`` defaults to the statement's own kind; a mode-only
    update must pass it (from ``is_guardrail_policy``) so a guardrail policy is not
    re-validated under ``FAIL_ON_ANY_FINDINGS``."""
    if guardrail is None:
        guardrail = is_guardrail_statement(statement) if statement is not None else False
    params: dict[str, Any] = {
        "policyEngineId": engine_id,
        "policyId": policy_id,
        "validationMode": validation_mode(guardrail=guardrail),
    }
    if statement is not None:
        params["definition"] = policy_definition(statement, guardrail=guardrail)
    if enforcement_mode is not None:
        params["enforcementMode"] = enforcement_mode
    if description:
        # PATCH semantics: omitted keeps the stored description. An empty string is
        # skipped like create_policy skips it — Description has min length 1, so
        # {"optionalValue": ""} fails client-side validation. (The model unsets a
        # description with an empty wrapper, `description={}`; nothing here does that.)
        params["description"] = {"optionalValue": description}
    return client.update_policy(**params)


def delete_policy(client: Any, *, engine_id: str, policy_id: str) -> dict[str, Any]:
    return client.delete_policy(policyEngineId=engine_id, policyId=policy_id)


def gateway_replace_params(gateway: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """UpdateGateway params rebuilt from a fresh GetGateway response, plus ``changes``.

    UpdateGateway uses replace semantics, so every supported mutable field
    (and an attached ``policyEngineConfiguration``) is echoed; ``changes`` win.
    """
    required = ("gatewayId", "name", "roleArn", "authorizerType")
    missing = [key for key in required if not gateway.get(key)]
    if missing:
        raise ValueError(f"gateway response missing required update fields: {', '.join(missing)}")
    params: dict[str, Any] = {
        "gatewayIdentifier": gateway["gatewayId"],
        "name": gateway["name"],
        "roleArn": gateway["roleArn"],
        "authorizerType": gateway["authorizerType"],
    }
    for field in (*_GATEWAY_UPDATE_FIELDS, "policyEngineConfiguration"):
        if gateway.get(field) is not None:
            params[field] = gateway[field]
    params.update(changes)
    return params


def gateway_update_params(
    gateway: dict[str, Any],
    policy_engine_configuration: dict[str, str],
) -> dict[str, Any]:
    """Rebuild UpdateGateway from a fresh GetGateway response.

    UpdateGateway uses replace semantics. Every supported mutable field is
    echoed and only ``policyEngineConfiguration`` is changed.
    """
    return gateway_replace_params(
        gateway, policyEngineConfiguration=dict(policy_engine_configuration)
    )


def update_gateway_policy_configuration(
    client: Any,
    *,
    gateway_id: str,
    engine_arn: str,
    mode: str,
) -> dict[str, Any]:
    gateway = get_gateway(client, gateway_id)
    return client.update_gateway(
        **gateway_update_params(gateway, {"arn": engine_arn, "mode": mode})
    )


def start_policy_generation(
    client: Any,
    *,
    engine_id: str,
    gateway_arn: str,
    name: str,
    text: str,
    client_token: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "policyEngineId": engine_id,
        "resource": {"arn": gateway_arn},
        "content": {"rawText": text},
        "name": name,
    }
    if client_token:
        params["clientToken"] = _client_token(client_token)
    return client.start_policy_generation(**params)


def get_policy_generation(
    client: Any,
    engine_id: str,
    generation_id: str,
) -> dict[str, Any]:
    return client.get_policy_generation(
        policyEngineId=engine_id,
        policyGenerationId=generation_id,
    )


def list_policy_generation_assets(
    client: Any,
    engine_id: str,
    generation_id: str,
) -> list[dict[str, Any]]:
    return _paginate(
        client,
        "list_policy_generation_assets",
        "policyGenerationAssets",
        policyEngineId=engine_id,
        policyGenerationId=generation_id,
    )


class PolicyStateError(RuntimeError):
    """A resource settled in a failure status; ``reasons`` are its ``statusReasons``."""

    def __init__(self, message: str, status: str, reasons: list[Any]):
        super().__init__(message)
        self.status = status
        self.reasons = [str(reason) for reason in reasons]


def _wait(
    getter: Callable[[], dict[str, Any]],
    *,
    ready: set[str],
    failures: set[str],
    label: str,
    timeout_s: int,
    interval_s: int,
    sleeper: Callable[[float], None],
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        detail = getter()
        status = str(detail.get("status") or "")
        if status in ready:
            return detail
        if status in failures:
            reasons = detail.get("statusReasons") or []
            raise PolicyStateError(f"{label} entered {status}: {reasons}", status, reasons)
        if time.monotonic() > deadline:
            raise TimeoutError(f"{label} still {status} after {timeout_s}s")
        sleeper(interval_s)


def wait_gateway_ready(
    client: Any,
    gateway_id: str,
    *,
    timeout_s: int = 600,
    interval_s: int = 5,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    return _wait(
        lambda: get_gateway(client, gateway_id),
        ready={"READY"},
        failures=GATEWAY_FAILURES,
        label=f"gateway {gateway_id}",
        timeout_s=timeout_s,
        interval_s=interval_s,
        sleeper=sleeper,
    )


def wait_gateway_policy_configuration(
    client: Any,
    gateway_id: str,
    *,
    engine_arn: str,
    mode: str,
    timeout_s: int = 600,
    interval_s: int = 5,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait for the exact Gateway Policy Engine attachment to settle."""
    deadline = time.monotonic() + timeout_s
    while True:
        detail = get_gateway(client, gateway_id)
        status = str(detail.get("status") or "")
        configuration = detail.get("policyEngineConfiguration") or {}
        if (
            status == "READY"
            and configuration.get("arn") == engine_arn
            and configuration.get("mode") == mode
        ):
            return detail
        if status in GATEWAY_FAILURES:
            reasons = detail.get("statusReasons") or []
            raise RuntimeError(f"gateway {gateway_id} entered {status}: {reasons}")
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"gateway {gateway_id} did not reach READY with "
                f"policy engine {engine_arn} in {mode} after {timeout_s}s"
            )
        sleeper(interval_s)


def wait_policy_engine_active(
    client: Any,
    engine_id: str,
    *,
    timeout_s: int = 600,
    interval_s: int = 5,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    return _wait(
        lambda: get_policy_engine(client, engine_id),
        ready={"ACTIVE"},
        failures=POLICY_ENGINE_FAILURES,
        label=f"policy engine {engine_id}",
        timeout_s=timeout_s,
        interval_s=interval_s,
        sleeper=sleeper,
    )


def wait_policy_active(
    client: Any,
    engine_id: str,
    policy_id: str,
    *,
    timeout_s: int = 600,
    interval_s: int = 5,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    return _wait(
        lambda: get_policy(client, engine_id, policy_id),
        ready={"ACTIVE"},
        failures=POLICY_FAILURES,
        label=f"policy {policy_id}",
        timeout_s=timeout_s,
        interval_s=interval_s,
        sleeper=sleeper,
    )


def wait_policy_deleted(
    client: Any,
    engine_id: str,
    policy_id: str,
    *,
    timeout_s: int = 600,
    interval_s: int = 5,
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            detail = get_policy(client, engine_id, policy_id)
        except client.exceptions.ResourceNotFoundException:
            return
        status = str(detail.get("status") or "")
        if status == "DELETE_FAILED":
            reasons = detail.get("statusReasons") or []
            raise RuntimeError(f"policy {policy_id} entered {status}: {reasons}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"policy {policy_id} still {status} after {timeout_s}s")
        sleeper(interval_s)
