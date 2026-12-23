"""What one Greenlight conversation may act on: its scope, and the providers that build one.

A scope is one MCP Gateway, the policy engine attached to it, that gateway's targets,
its ``PolicyBuilder-<gateway id>`` dashboard and a results location. Every ARN or name
the model writes is checked against the active scope (``commands.parse``), never
against fixed prefixes.

Two providers:

* ``refund_lab_scope`` — the refund workshop's instructor-bound lab (unchanged
  behaviour): its gateway and engine from ``settings.refund_workshop``, plus the lab's
  own ``rw90-…`` roles, functions, buckets, runtime and knowledge base.
* ``gateway_scope`` — any MCP Gateway this workspace manages in Launchpad (the
  governance page's **Manage** tags) with a policy engine attached. Read live from
  AgentCore when a conversation opens and again before every turn and confirmation.

``GreenlightScope`` itself is pure.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from app.core.errors import AppError

logger = logging.getLogger("launchpad.greenlight")

ScopeKind = Literal["refund_lab", "gateway"]
# where a gateway's APPLICATION_LOGS land when its delivery uses the conventional name
VENDED_GATEWAY_LOGS = "/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/"
# services whose ARNs carry no Region (IAM, CloudWatch dashboards) or no Region and no
# account (S3); every other ARN must name the scope's own account and Region
_NO_REGION = frozenset({"iam", "cloudwatch", "s3"})
_NO_ACCOUNT = frozenset({"s3"})
SCOPE_KINDS: tuple[str, ...] = ("refund_lab", "gateway")


@dataclass(frozen=True)
class GreenlightScope:
    kind: ScopeKind
    # names the plugin's project folder and the default results prefix
    key: str
    account: str
    region: str
    gateway_id: str
    engine_id: str
    results_bucket: str
    results_prefix: str
    # the gateway's execution role (Switch to enforce passes it to UpdateGateway)
    gateway_role_arn: str = ""
    # Lambda functions the gateway's targets invoke (unqualified ARNs)
    target_function_arns: tuple[str, ...] = ()
    # AgentCore Runtime name prefixes the plugin may read (the agent behind the gateway)
    runtime_prefixes: tuple[str, ...] = ()
    # name prefixes of other resources the scope owns (the refund lab's ``rw90-…``)
    resource_prefixes: tuple[str, ...] = ()
    knowledge_base_ids: tuple[str, ...] = ()
    # AWS Context graphs in the account (the refund lab's evidence source)
    context_read: bool = False
    # extra CloudWatch Logs groups the gateway's APPLICATION_LOGS go to (the refund lab
    # names its own); ``log_groups`` adds the conventional vended-logs name
    extra_log_groups: tuple[str, ...] = ()
    # the gateway's name (GetGateway's `name`), which some plugin questions take
    name: str = ""
    # False when this resolution could not read the gateway's log deliveries, so
    # ``extra_log_groups`` may lack a group it really delivers to (state.check says so)
    deliveries_read: bool = True

    # ---- derived names ----
    @property
    def base(self) -> str:
        return f"arn:aws:bedrock-agentcore:{self.region}:{self.account}"

    @property
    def gateway_arn(self) -> str:
        return f"{self.base}:gateway/{self.gateway_id}"

    @property
    def engine_arn(self) -> str:
        return f"{self.base}:policy-engine/{self.engine_id}"

    @property
    def dashboard(self) -> str:
        """The dashboard the plugin's Enforce writes."""
        return f"PolicyBuilder-{self.gateway_id}"

    @property
    def log_groups(self) -> tuple[str, ...]:
        """The log groups ``--log-group`` and ``target.logGroup`` may name: the gateway's
        APPLICATION_LOGS group under its conventional vended-logs name, and any the
        scope provider names (exact names, never a substring match)."""
        return (f"{VENDED_GATEWAY_LOGS}{self.gateway_id}", *self.extra_log_groups)

    def log_group_ok(self, name: str) -> bool:
        return name in self.log_groups

    @property
    def gateway_name(self) -> str:
        """The gateway's name; an AgentCore gateway id is ``<name>-<10 characters>``."""
        return self.name or self.gateway_id.rsplit("-", 1)[0]

    @property
    def gateway_role_name(self) -> str:
        return self.gateway_role_arn.rsplit("/", 1)[-1] if self.gateway_role_arn else ""

    # ---- checks ----
    def bucket_ok(self, bucket: str) -> bool:
        return bucket == self.results_bucket or any(
            bucket.startswith(p + "-") for p in self.resource_prefixes
        )

    def value_ok(self, value: str) -> bool:
        """A bare gateway / engine / runtime / bucket / function value (not an ARN)."""
        return (
            value in (self.gateway_id, self.engine_id, self.results_bucket)
            or any(value.startswith(p) for p in self.runtime_prefixes)
            or any(value.startswith(p + "-") for p in self.resource_prefixes)
            or value in {a.rsplit(":", 1)[-1] for a in self.target_function_arns}
        )

    def arn_ok(self, arn: str) -> bool:
        parts = arn.split(":", 5)
        if len(parts) != 6 or parts[1] != "aws":
            return False
        _, _, service, region, account, resource = parts
        if account != ("" if service in _NO_ACCOUNT else self.account):
            return False
        if region != ("" if service in _NO_REGION else self.region):
            return False
        prefixes = self.resource_prefixes
        if service == "bedrock-agentcore":
            gateway = f"gateway/{self.gateway_id}"
            engine = f"policy-engine/{self.engine_id}"
            return (
                resource in (gateway, engine)
                or resource.startswith((gateway + "/", engine + "/"))
                or any(resource.startswith("runtime/" + p) for p in self.runtime_prefixes)
            )
        if service == "iam":
            if self.gateway_role_name and resource == f"role/{self.gateway_role_name}":
                return True
            return any(
                resource.startswith((f"role/{p}-", f"role/launchpad-agent-{p}-"))
                for p in prefixes
            )
        if service == "s3":
            return self.bucket_ok(resource.split("/", 1)[0])
        if service == "logs":
            # log-group:<name> or log-group:<name>:* — the exact name, never a substring
            name = resource.removeprefix("log-group:")
            name = name[:-2] if name.endswith(":*") else name
            return resource.startswith("log-group:") and self.log_group_ok(name)
        if service == "cloudwatch":
            return resource.startswith(f"dashboard/{self.dashboard}")
        if service == "lambda":
            name = resource.removeprefix("function:").split(":", 1)[0]
            return any(a.rsplit(":", 1)[-1] == name for a in self.target_function_arns) or any(
                name.startswith(p + "-") for p in prefixes
            )
        if service == "bedrock":
            return resource in {f"knowledge-base/{k}" for k in self.knowledge_base_ids}
        if service == "context":
            return self.context_read and account == self.account and region == self.region
        return False

    def facts(self, profile: str) -> dict[str, str]:
        """The fixed values the model is told and the command checks hold it to."""
        return {
            "scope": self.kind,
            "profile": profile,
            "region": self.region,
            "account": self.account,
            "gateway_id": self.gateway_id,
            "gateway_arn": self.gateway_arn,
            "policy_engine_arn": self.engine_arn,
            "dashboard": self.dashboard,
            "results_bucket": self.results_bucket,
            "results_key_prefix": self.results_prefix,
            "project_dir": "<project>",
        }


# ---------------------------------------------------------------------------
# results location
# ---------------------------------------------------------------------------


def results_location(cfg: Any, ws: Any, key: str) -> tuple[str, str] | None:
    """(bucket, key prefix) for one scope: the operator's ``results_bucket`` /
    ``results_prefix`` when set (``{scope}`` in the prefix becomes the scope key), else
    the workspace artifacts bucket under ``greenlight/<scope key>/``."""
    bucket = cfg.results_bucket or (ws.resources or {}).get("artifacts_bucket")
    if not isinstance(bucket, str) or not bucket:
        return None
    template = cfg.results_prefix or "greenlight/{scope}/"
    prefix = template.replace("{scope}", key)
    return bucket, prefix if prefix.endswith("/") else prefix + "/"


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------


def is_refund_lab(ws: Any, project: str | None) -> bool:
    """Whether this project is the configured lab project (settings and ledger only)."""
    from app.services import refund_workshop

    return ws.id == "default" and refund_workshop.configured(
        ws.account_id, ws.region, project) is not None


def refund_lab_scope(ws: Any, project: str | None, cfg: Any) -> GreenlightScope | None:
    """The refund workshop lab, when this project is its configured lab project."""
    from app.services import refund_workshop

    if ws.id != "default":
        return None
    lab = refund_workshop.configured(ws.account_id, ws.region, project)
    if lab is None:
        return None
    artifacts = (ws.resources or {}).get("artifacts_bucket")
    if not isinstance(artifacts, str) or not refund_workshop.artifacts_ok(lab, artifacts):
        return None
    location = results_location(cfg, ws, lab.prefix)
    if location is None:
        return None
    return GreenlightScope(
        kind="refund_lab",
        key=lab.prefix,
        account=lab.account_id,
        region=lab.region,
        gateway_id=lab.gateway_id,
        engine_id=lab.engine_id,
        results_bucket=location[0],
        results_prefix=location[1],
        gateway_role_arn=f"arn:aws:iam::{lab.account_id}:role/{lab.prefix}-gateway",
        target_function_arns=(
            f"arn:aws:lambda:{lab.region}:{lab.account_id}:function:{lab.prefix}-tool",
        ),
        runtime_prefixes=(lab.prefix.replace("-", "_") + "_",),
        resource_prefixes=(lab.prefix,),
        knowledge_base_ids=(lab.knowledge_base_id,),
        context_read=True,
        # the lab's gateway delivers its APPLICATION_LOGS here (instructor/lab.py)
        extra_log_groups=(f"{VENDED_GATEWAY_LOGS}{lab.prefix}",),
        name=f"{lab.prefix}-refund",
    )


def _unavailable(code: str, message: str, status: int = 409) -> AppError:
    return AppError(f"greenlight_steward.{code}", message, status_code=status)


def _target_functions(targets: list[dict[str, Any]]) -> tuple[str, ...]:
    out: list[str] = []
    for target in targets:
        mcp = ((target.get("targetConfiguration") or {}).get("mcp") or {})
        arn = (mcp.get("lambda") or {}).get("lambdaArn")
        if isinstance(arn, str) and arn.startswith("arn:aws:lambda:"):
            # unqualified: a version or alias suffix names the same function
            parts = arn.split(":")
            out.append(":".join(parts[:7]))
    return tuple(sorted(set(out)))


def _other_gateways_on(control: Any, gateway_id: str, engine_arn: str) -> list[str]:
    """The ids of the account's other gateways that use this policy engine (ListGateways
    and a GetGateway each, every time the scope is resolved). A gateway that cannot be
    read fails the resolution: it might be one of them."""
    from concurrent.futures import ThreadPoolExecutor

    from app.services.agentcore import policy as policy_api

    ids = [item["gatewayId"] for item in policy_api.list_gateways(control)
           if item["gatewayId"] != gateway_id]

    def engine_of(other: str) -> str:
        try:
            found = policy_api.get_gateway(control, other)
        except control.exceptions.ResourceNotFoundException:
            return ""  # deleted since it was listed
        return (found.get("policyEngineConfiguration") or {}).get("arn") or ""

    with ThreadPoolExecutor(max_workers=8) as pool:
        engines = list(pool.map(engine_of, ids))
    return sorted(other for other, arn in zip(ids, engines, strict=True) if arn == engine_arn)


def gateway_scope(ws: Any, gateway_id: str, cfg: Any, control: Any) -> GreenlightScope:
    """A gateway this workspace manages in Launchpad, with a policy engine attached.

    Reads ``GetGateway``, its tags and its targets (``ListGatewayTargets`` /
    ``GetGatewayTarget``) through ``control``; raises a 404/409 ``AppError`` naming
    what is missing instead of returning a partial scope."""
    from app.services.agentcore import policy as policy_api

    try:
        gateway = policy_api.get_gateway(control, gateway_id)
    except control.exceptions.ResourceNotFoundException as exc:
        raise _unavailable("gateway_not_found", f"Gateway {gateway_id} was not found",
                           404) from exc
    if gateway.get("protocolType") != "MCP":
        raise _unavailable("gateway_unsupported", "Greenlight governs MCP Gateways only")
    if not policy_api.is_managed(policy_api.list_tags(control, gateway["gatewayArn"])):
        raise _unavailable(
            "gateway_not_managed",
            "Manage the Gateway on the governance page before opening Greenlight for it",
        )
    engine_arn = (gateway.get("policyEngineConfiguration") or {}).get("arn") or ""
    if not engine_arn:
        raise _unavailable(
            "no_policy_engine",
            "Attach a policy engine to the Gateway on the governance page first",
        )
    arn_parts = str(gateway["gatewayArn"]).split(":")
    if arn_parts[3:5] != [ws.region, ws.account_id]:
        raise _unavailable("gateway_unsupported", "The Gateway is not in this workspace")
    if getattr(cfg, "isolation", None) is not None:
        # isolated, the plugin's credentials cover the whole engine: it must be this
        # gateway's alone, or they would reach policies that govern other gateways
        others = _other_gateways_on(control, gateway_id, engine_arn)
        if others:
            raise _unavailable(
                "engine_shared",
                "This Gateway's policy engine is also attached to "
                f"{', '.join(others)}. With the plugin isolated, Greenlight acts only on an "
                "engine that one Gateway uses: attach an engine of its own to this Gateway.",
            )
    location = results_location(cfg, ws, gateway_id)
    if location is None:
        raise _unavailable("no_results_bucket", "This workspace has no artifacts bucket; "
                           "set results_bucket in the Greenlight settings")
    targets = policy_api.list_gateway_target_details(control, gateway_id)
    log_groups, deliveries_read = delivered_log_groups(ws, str(gateway["gatewayArn"]))
    return GreenlightScope(
        kind="gateway",
        key=gateway_id,
        account=ws.account_id,
        region=ws.region,
        gateway_id=gateway_id,
        engine_id=engine_arn.rsplit("/", 1)[-1],
        results_bucket=location[0],
        results_prefix=location[1],
        gateway_role_arn=str(gateway.get("roleArn") or ""),
        extra_log_groups=log_groups,
        deliveries_read=deliveries_read,
        name=str(gateway.get("name") or ""),
        target_function_arns=_target_functions(targets),
    )


def delivered_log_groups(ws: Any, gateway_arn: str) -> tuple[tuple[str, ...], bool]:
    """The CloudWatch Logs groups the gateway's APPLICATION_LOGS are delivered to, in
    the workspace's own account and Region: DescribeDeliverySources (the gateway's),
    DescribeDeliveries (theirs) and GetDeliveryDestination (each one's log group).
    Read each time a gateway scope is resolved (opening a conversation, every turn and
    every confirmation), so a delivery added or removed since applies at once. Returns
    ``(log groups, read)``; a read that fails logs a warning and leaves only the
    conventional name (``GreenlightScope.log_groups``), with ``read`` False. The scope
    never widens past exact names."""
    client_of = getattr(ws, "client", None)
    if client_of is None:
        return (), True
    try:
        logs = client_of("logs")
        sources: set[str] = set()
        token = None
        while True:
            page = logs.describe_delivery_sources(**({"nextToken": token} if token else {}))
            for source in page.get("deliverySources") or []:
                if (gateway_arn in (source.get("resourceArns") or [])
                        and source.get("logType") == "APPLICATION_LOGS"):
                    sources.add(str(source.get("name")))
            token = page.get("nextToken")
            if not token:
                break
        if not sources:
            return (), True
        destinations: set[str] = set()
        token = None
        while True:
            page = logs.describe_deliveries(**({"nextToken": token} if token else {}))
            for delivery in page.get("deliveries") or []:
                if delivery.get("deliverySourceName") in sources:
                    arn = str(delivery.get("deliveryDestinationArn") or "")
                    destinations.add(arn.rsplit(":delivery-destination:", 1)[-1])
            token = page.get("nextToken")
            if not token:
                break
        prefix = f"arn:aws:logs:{ws.region}:{ws.account_id}:log-group:"
        found: list[str] = []
        for name in sorted(destinations):
            config = (logs.get_delivery_destination(name=name).get("deliveryDestination")
                      or {}).get("deliveryDestinationConfiguration") or {}
            arn = str(config.get("destinationResourceArn") or "")
            if arn.startswith(prefix):
                group = arn[len(prefix):]
                found.append(group[:-2] if group.endswith(":*") else group)
        return tuple(sorted(set(found))), True
    except Exception as exc:  # noqa: BLE001 — best effort: the conventional name applies
        # the error's type and AWS code only: no credentials, no request details
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        logger.warning("greenlight: could not read the log deliveries of gateway %s (%s%s); "
                       "only its conventional log group is in scope this time",
                       gateway_arn.rsplit("/", 1)[-1], type(exc).__name__,
                       f" {code}" if code else "")
        return (), False
