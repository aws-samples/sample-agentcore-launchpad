"""A single, instructor-bound refund lab. No binding comes from the portable recipe."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import REPO_ROOT, get_settings
from app.core.errors import AppError
from app.core.project_scope import current_project

SAMPLE = REPO_ROOT / "samples" / "refund-workshop"
# `app.models.projects.PROJECT_ID_PATTERN`, copied: importing the models here would
# build the database engine before `instructor/serve.py` points it at the lab's
# private database. A test keeps the two equal.
DEPARTMENT_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{1,31}$"
# The Regions the lab supports. The binding names exactly one; every ARN derives from it.
REGIONS = ("us-east-1", "us-west-2")
# The lab's connection ID, as the instructor binds it: never an ARN.
CONNECTION_ID_PATTERN = r"^[a-zA-Z0-9-]{3,128}$"
# A connection ARN, split on its fixed separators only; `connection_id` checks each part.
_CONNECTION_ARN = re.compile(
    r"arn:(?P<partition>[^:]*):(?P<service>[^:]*):(?P<region>[^:]*):(?P<account>[^:]*):"
    r"(?P<kind>[^:/]*)/(?P<id>[^/]*)"
)


def recipe_template() -> dict:
    return json.loads((SAMPLE / "template.json").read_text(encoding="utf-8"))


class Lab(BaseModel):
    """Operator-owned values for one lab project.

    A dedicated local Dev instance needs the first eight fields. A shared
    production console also needs ``department_id``: it names the department the
    lab project must belong to, and its absence keeps a Dev binding closed there.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    account_id: str = Field(pattern=r"^[0-9]{12}$")
    region: str = Field(pattern="^(?:" + "|".join(REGIONS) + ")$")
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,31}$")
    prefix: str = Field(pattern=r"^rw90-[0-9a-f]{12}$")
    knowledge_base_id: str = Field(pattern=r"^[A-Z0-9]{10}$")
    connection_id: str = Field(pattern=CONNECTION_ID_PATTERN)
    gateway_id: str = Field(pattern=r"^[a-z0-9-]+-[a-z0-9]{10}$", max_length=128)
    engine_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{3,128}$")
    # Omitted from dumps when unset: the Dev launcher re-serialises this binding
    # into ``Settings.refund_workshop``, a mapping of strings.
    department_id: str | None = Field(
        default=None, pattern=DEPARTMENT_ID_PATTERN, exclude_if=lambda v: v is None
    )
    # Optional IAM managed policy set as the permissions boundary of the lab's per-agent
    # execution role; "" keeps the role boundary-free. Checked by `role_boundary`, so a
    # malformed value is reported rather than silently disabling the lab.
    agent_role_boundary_arn: str = Field(default="", max_length=2048)

    @property
    def bucket(self) -> str:
        """The instructor's data bucket (KB files, control marker), never a package."""
        return self.prefix + "-data"

    @property
    def kb(self) -> str:
        return (
            f"arn:aws:bedrock:{self.region}:{self.account_id}:"
            f"knowledge-base/{self.knowledge_base_id}"
        )

    @property
    def base(self) -> str:
        return f"arn:aws:bedrock-agentcore:{self.region}:{self.account_id}"


def connection_id(lab: Lab, value: object) -> str | None:
    """The connection ID a mapping names, or None when it is not a connection of this lab's
    account and Region.

    GetAgentContext reads ``connectionMappings[].connectionId`` back as the full ARN
    ``arn:aws:context:<region>:<account>:connection/<id>`` even when the mapping was
    created with the bare ID; a bare ID resolves in the caller's account and Region.
    Every ARN part is checked, so a same-named connection elsewhere never matches.
    """
    if not isinstance(value, str):
        return None
    if re.fullmatch(CONNECTION_ID_PATTERN, value):
        return value
    arn = _CONNECTION_ARN.fullmatch(value)
    if (
        not arn
        or arn["partition"] != "aws"
        or arn["service"] != "context"
        or arn["region"] != lab.region
        or arn["account"] != lab.account_id
        or arn["kind"] != "connection"
        or not re.fullmatch(CONNECTION_ID_PATTERN, arn["id"])
    ):
        return None
    return arn["id"]


def require(ok: object) -> None:
    if not ok:
        raise AppError(
            "agent.workshop_mismatch",
            "The instructor must verify the Dev project, source and isolated refund target.",
            status_code=422,
        )


def shared_console() -> bool:
    """A production console that other labs share, behind its own login.

    A Dev console is the instructor's dedicated one: its artifacts bucket is the
    lab's data bucket. A shared console keeps its own artifacts bucket.
    """
    return get_settings().run_mode == "prod"


def artifacts_ok(lab: Lab, artifacts: object) -> bool:
    """Where packages go: the workspace artifacts bucket, which a Dev console
    must have set to the lab's own data bucket."""
    if not isinstance(artifacts, str) or not artifacts:
        return False
    return shared_console() or artifacts == lab.bucket


# An IAM managed policy ARN: no region, a 12-digit account or `aws` (AWS managed), an
# optional `/path/` of printable ASCII segments, and a policy name.
_POLICY_ARN = re.compile(
    r"arn:(?P<partition>aws[a-z-]*):iam::(?P<account>[0-9]{12}|aws):policy/"
    r"(?:[\x21-\x2e\x30-\x7e]+/)*[A-Za-z0-9+=,.@_-]{1,128}"
)


def role_boundary(lab: Lab, partition: str, account: str) -> str:
    """The configured boundary ARN for the per-agent role, or "" when none is set."""
    arn = lab.agent_role_boundary_arn
    if not arn:
        return ""
    match = _POLICY_ARN.fullmatch(arn)
    if (
        not match
        or match["partition"] != partition
        or account != lab.account_id
        or match["account"] not in (account, "aws")
    ):
        # the lab's binding-mismatch code (and its console copy); the message names the key
        raise AppError(
            "agent.workshop_mismatch",
            "refund_workshop.agent_role_boundary_arn must be an IAM managed policy ARN "
            "in this account or an AWS managed policy",
            status_code=422,
        )
    return arn


def agent_role_boundary(spec, ctx) -> str:
    """The boundary the lab's execution role must carry ("" = none), for this context."""
    lab = bound(spec, ctx.account_id, ctx.region, current_project())
    return role_boundary(lab, ctx.partition, ctx.account_id)


def configured(account: str, region: str, project: str | None) -> Lab | None:
    settings = get_settings()
    if not settings.refund_workshop:
        return None
    try:
        lab = Lab.model_validate(settings.refund_workshop)
    except ValidationError:
        return None
    if settings.run_mode == "prod":
        from app.routers.auth import enabled as login_enabled

        # A shared console opens the lab only for a complete binding and only
        # behind its console login. An open console never serves it.
        if not lab.department_id or not login_enabled(settings):
            return None
    if (
        not settings.per_agent_execution_roles
        or project in (None, "default")
        or (account, region, project) != (lab.account_id, lab.region, lab.project_id)
        or not lab.gateway_id.startswith(lab.prefix + "-refund-")
    ):
        return None
    # The default workspace tier and project bindings are ledger-owned. A shared
    # project in a dedicated sandbox is required because an isolated project's
    # boundary does not grant this instructor Gateway.
    from app.core.db import SessionLocal
    from app.models.ledger import Workspace
    from app.models.projects import Project, ProjectWorkspace
    from app.services.project_isolation import is_isolated

    with SessionLocal() as db:
        ws = db.get(Workspace, "default")
        owner = db.get(Project, project)
        if (
            not ws
            or ws.tier != "dev"
            or (ws.account_id, ws.region) != (account, region)
            or not artifacts_ok(lab, (ws.resources or {}).get("artifacts_bucket"))
            or not owner
            or owner.status != "active"
            or bool(lab.department_id and owner.department_id != lab.department_id)
            or is_isolated(owner)
            or not db.get(ProjectWorkspace, (project, ws.id))
        ):
            return None
    return lab


def classroom(ws, project: str | None) -> dict:
    lab = configured(ws.account_id, ws.region, project)
    artifacts = ws.resources.get("artifacts_bucket")
    if not lab or ws.id != "default" or not artifacts_ok(lab, artifacts):
        return {"enabled": False}
    return {"enabled": True, "name": lab.prefix + "-agent", "recipe": portable_recipe()}


def portable_recipe() -> dict:
    # Only the immutable teaching inputs cross the export boundary. No stored agent
    # spec, raw source code, live IAM data, resource IDs or approval records.
    recipe = recipe_template()
    docs = [*recipe["initial_documents"], recipe["later_document"], "rule.zh.md"]
    recipe["documents"] = {name: (SAMPLE / name).read_text(encoding="utf-8") for name in docs}
    recipe["cases"] = json.loads((SAMPLE / "cases.json").read_text(encoding="utf-8"))
    return recipe


def check_shape(spec) -> None:
    extra = set(spec.model_dump(exclude_defaults=True)) - {
        "name",
        "display_name",
        "method",
        "model_id",
        "system_prompt",
        "strands_harness",
        "refund_workshop",
        "agent_context",
        "runtime_config",
        "memory",
        "filesystem",
        "inbound_auth",
        "network",
    }
    ref = spec.agent_context
    runtime = spec.runtime_config
    if spec.network is not None and not getattr(spec.network, "profile_id", None):
        raise ValueError("Select a workspace network profile for the refund workshop")
    if (
        extra
        or (
            runtime is not None
            and (
                runtime.platform_version != "V2"
                or runtime.billing_model != "consumption"
                or runtime.cpu_architecture != "ARM64"
            )
        )
        or not spec.strands_harness
        or spec.method != "zip_runtime"
        or spec.model_id != recipe_template()["runtime"]["model_id"]
        or spec.model_source != "bedrock"
        or spec.protocol != "http"
        or not ref
        or ref.gateway_id
        or ref.via == "gateway"
        or ref.tools != ["AgenticRetrieveStream"]
        or spec.memory.short_term
        or spec.memory.long_term
        or spec.memory.memory_id
        or spec.filesystem.session_storage
        or spec.filesystem.outputs
        or spec.filesystem.mounts
        or spec.filesystem.efs
        or spec.filesystem.s3_files
        or (spec.inbound_auth and spec.inbound_auth.mode != "iam")
    ):
        raise ValueError("Choose the isolated HTTP Strands Harness recipe and one Agent Context")


def bound(spec, account: str, region: str, project: str | None) -> Lab:
    check_shape(spec)
    lab = configured(account, region, project)
    if lab is None:
        raise AppError("agent.workshop_disabled", "Refund lab unavailable here", status_code=422)
    # The lab's own ARNs are all in the `aws` partition (see `Lab.kb`).
    role_boundary(lab, "aws", account)
    ref = spec.agent_context
    require(
        spec.name == lab.prefix + "-agent"
        and len(ref.sources) == 1
        and not ref.skipped
        and ref.sources[0].kind == "knowledge_base"
        and ref.sources[0].arn == lab.kb
        and not ref.sources[0].s3_locations
    )
    return lab


def check_owner(agent, ws) -> None:
    """Check the local binding even for direct Contexts without a governance row."""
    from app.schemas.agent import AgentSpec
    from app.services.workspace import context_for_workspace

    require(agent.workspace_id == "default" and agent.project_id == current_project())
    ws = ws or context_for_workspace(agent.workspace_id)
    require(ws.id == agent.workspace_id)
    try:
        spec = AgentSpec.model_validate(agent.spec)
    except ValidationError as exc:
        raise AppError(
            "agent.workshop_mismatch", "Invalid workshop binding", status_code=403
        ) from exc
    lab = bound(spec, ws.account_id, ws.region, agent.project_id)
    require(
        agent.name == spec.name
        and agent.method == spec.method
        and artifacts_ok(lab, ws.resources.get("artifacts_bucket"))
    )


def validate_binding(spec, ws) -> None:
    """Re-read the source and target at save and deploy time, including job resume."""
    from app.services import aws_context
    from app.services.agentcore import refund_gateway

    lab = bound(spec, ws.account_id, ws.region, current_project())
    require(ws.id == "default" and artifacts_ok(lab, ws.resources.get("artifacts_bucket")))
    if shared_console():
        # A Dev console's launcher checks this before it serves. A shared console
        # has no launcher, so check here at save and deploy, read-only.
        require(owns_data_bucket(ws, lab))
    detail = aws_context.active_detail(ws, spec.agent_context.agent_context_id)
    mapped = aws_context.mapped_connection_ids(detail)
    require([connection_id(lab, value) for value in mapped] == [lab.connection_id])
    sources, skipped = aws_context.resolve_sources(ws, detail)
    require(sources == [{"kind": "knowledge_base", "arn": lab.kb}] and not skipped)
    require(
        refund_gateway.matches(
            ws,
            gateway_id=lab.gateway_id,
            gateway_arn=lab.base + ":gateway/" + lab.gateway_id,
            engine_arn=lab.base + ":policy-engine/" + lab.engine_id,
            function_arn=f"arn:aws:lambda:{lab.region}:{lab.account_id}:function:{lab.prefix}-tool",
        )
    )


def owns_data_bucket(ws, lab: Lab) -> bool:
    """The instructor's ``lab.py own_bucket`` check, read-only: the data bucket
    is in this account, carries a ``RefundLab`` ownership tag and blocks all
    public access. The tag value is the instructor's private owner token, so
    only its presence is checked here."""
    from botocore.exceptions import BotoCoreError, ClientError

    s3 = ws.client("s3")
    args = {"Bucket": lab.bucket, "ExpectedBucketOwner": lab.account_id}
    try:
        tags = s3.get_bucket_tagging(**args).get("TagSet") or []
        block = s3.get_public_access_block(**args).get("PublicAccessBlockConfiguration") or {}
    except (BotoCoreError, ClientError):
        return False
    return any(t.get("Key") == "RefundLab" and t.get("Value") for t in tags) and (
        sum(bool(v) for v in block.values()) == 4
    )


def runtime_env(spec, workspace_id: str, resources: dict) -> dict[str, str]:
    s = get_settings()
    lab = bound(spec, s.account_id, s.region, current_project())
    require(workspace_id == "default" and artifacts_ok(lab, resources.get("artifacts_bucket")))
    return {
        "RW_CONTROL_BUCKET": lab.bucket,
        "RW_REFUND_GATEWAY": lab.gateway_id,
        "RW_ENGINE_ARN": lab.base + ":policy-engine/" + lab.engine_id,
    }


def narrow(spec, ctx, statements: list[dict[str, Any]], runtime_name: str) -> list[dict]:
    lab = bound(spec, ctx.account_id, ctx.region, current_project())
    require(artifacts_ok(lab, ctx.artifacts_bucket) and not ctx.inference_profile_arns)
    expected = {
        "BedrockModels",
        "AgentContextRead",
        "AgentContextMcp",
        "AgentContextKb",
        "Telemetry",
    }
    selected = [s for s in statements if s["Sid"] in expected]
    require(len(selected) == len(expected) and {s["Sid"] for s in selected} == expected)
    for s in selected:
        if s["Sid"] == "Telemetry":
            # Runtime IDs append a six-hex nonce and a service-generated suffix.
            s["Resource"] = [
                r.replace("/runtimes/*", f"/runtimes/{runtime_name}_??????-*")
                for r in s["Resource"]
            ]
        if s["Sid"] == "AgentContextMcp":
            s["Condition"] = {"StringEquals": {"aws:RequestedRegion": lab.region}}
    selected.append(
        {
            "Sid": "WorkshopRefund",
            "Effect": "Allow",
            "Action": ["bedrock-agentcore:GetGateway", "bedrock-agentcore:InvokeGateway"],
            "Resource": [lab.base + ":gateway/" + lab.gateway_id],
        }
    )
    return selected
