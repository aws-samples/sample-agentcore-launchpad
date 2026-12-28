"""AgentSpec — the one artifact every creation method converges into."""

import re
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.core.config import Settings, get_settings
from app.schemas.attachments import AttachmentRequest, SessionIdField
from app.schemas.delegation import Delegation, check_delegation
from app.schemas.inbound_auth import JWT_CAPABLE_METHODS, InboundAuth
from app.schemas.requirements import assert_all_pinned, assert_plain_ranges, pin_to_platform
from app.schemas.runtime_config import (
    DEFAULT_CPU_ARCHITECTURE,
    RUNTIME_CONFIG_METHODS,
    X86_METHODS,
    RuntimeConfig,
)
from app.schemas.strands_builder import (
    CODE_INTERPRETER_ID_RE,
    STRANDS_TOOLS_REQUIREMENT,
    AgentToolRef,
    ConversationConfig,
    CustomTool,
    FewShotExample,
    ModelParams,
    ModelProvider,
    RetryConfig,
    SandboxTool,
    StrandsTool,
    StrandsToolConfig,
    ToolHooks,
    check_builder_fields,
)
from app.services.agentcore.filesystem_kinds import OUTPUTS_DEFAULT_PATH
from app.templates import agent_context_support, context_layer_support

# Latest Sonnet inference profile available in the target account (verified via
# bedrock list-inference-profiles; there is no "sonnet-5" profile).
# Kimi K3 through its global inference profile (Converse + tool use probed in
# us-east-1 and us-west-2, 2026-11-04; GLM-5.3 before that). Mirrors the
# console's SPEC_DEFAULT_MODEL_ID (frontend/src/lib/models.ts).
DEFAULT_MODEL_ID = Settings.model_fields["agent_default_model_id"].default  # built-in


def agent_default_model_id() -> str:
    """The model a new spec without one gets: settings.agent_default_model_id (env
    LAUNCHPAD_AGENT_DEFAULT_MODEL_ID, or the admin Models page)."""
    return get_settings().agent_default_model_id.strip() or DEFAULT_MODEL_ID

# The Claude Agent SDK (method "container") can only drive Claude, so a container
# spec that names no model gets this instead of the platform default. Mirrors the
# console's claude-only default (defaultModelFor(source, claudeOnly)). Configurable
# as settings.claude_sdk_model_id (env LAUNCHPAD_CLAUDE_SDK_MODEL_ID) — to another
# Claude id only: the SDK cannot drive any other family.
CLAUDE_SDK_DEFAULT_MODEL_ID = Settings.model_fields["claude_sdk_model_id"].default  # built-in


def claude_sdk_default_model_id() -> str:
    return get_settings().claude_sdk_model_id.strip() or CLAUDE_SDK_DEFAULT_MODEL_ID

Method = Literal["harness", "zip_runtime", "container", "studio", "byoc"]

# Which agent SDK the "container" method packages. The console presents that
# method as the "Other Agent SDK" entrance with this as a second-level choice,
# so the category can gain members without migrating stored specs. There is
# deliberately NO dispatch on this field yet: with one member, a dispatch table
# would be an abstraction over nothing — app/deployer/container.py and
# app/templates/claude_sdk_agent/ stay unconditional until a second SDK exists.
AgentSdk = Literal["claude_agent_sdk"]

# Which model-hosting surface the model_id belongs to. It selects the harness
# bedrockModelConfig.apiFormat (mantle → responses, bedrock → converse_stream);
# both stay on the bedrockModelConfig union branch, so no API key is involved.
ModelSource = Literal["bedrock", "mantle"]

# Per-model-call reasoning effort for OpenAI GPT-5.x / GPT-6 models (same effort
# scale). Consumed by the harness method only and only for an OpenAI model reached
# through native Bedrock (``model_source="bedrock"``), where the platform knows the exact Converse
# pass-through shape (``additionalModelRequestFields.reasoning.effort``). Absent ⇒
# nothing is sent and the model's own default applies.
ReasoningEffort = Literal["low", "medium", "high"]

# Ceiling for ``AgentSpec.max_tokens`` (per model call). The service model bounds
# ``bedrockModelConfig.maxTokens`` from below only; a too-large value surfaces as a
# model-side validation error, so this cap is a sanity bound, not a model catalogue.
MAX_TOKENS_CEILING = 131072
# Per-call ceiling a Harness on an OpenAI GPT model gets when the spec sets none: the
# service default is too small for their hidden reasoning (live 2026-10-04: a GPT-6
# call reasoned for 95 s and stopped at max_tokens before writing any answer). Other
# families keep the service default — Bedrock rejects a value above a model's limit.
DEFAULT_GPT_MAX_TOKENS = 65536


def display_name_of(spec: dict[str, Any] | None) -> str | None:
    """The stored spec's ``display_name`` (None when unset) — list/detail projection.

    Read defensively: specs written before the field existed simply lack it.
    """
    value = (spec or {}).get("display_name")
    return (value.strip() or None) if isinstance(value, str) else None


def is_openai_model_id(model_id: str) -> bool:
    """``openai.<model>`` bare id or any inference-profile-prefixed form of it."""
    return "openai." in model_id


# Methods that can mount managed knowledge bases. studio is excluded: its code is
# the retired canvas's own output, which has no place to inject a retrieval tool.
KB_METHODS = {"harness", "zip_runtime", "container"}

# A named, platform-owned bundle of local @tool functions compiled into the
# generated runtime. Deliberately NOT a ToolRef.type member: every existing member
# denotes an *external* resource that drives IAM and deployer behaviour, while a
# toolkit drives neither — it only changes which functions the template emits.
# Adding it to ToolRef would put a member inside _uses_gateway()'s blast radius
# (app/services/agent_iam.py) that needs no workload token.
# See app/templates/toolkits/ and .trellis/spec/launchpad/agent-toolkits.md.
Toolkit = Literal["hr_assistant"]


_REST_TOOL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
CONNECTION_NAME_RE = r"^[a-zA-Z0-9\-_]{1,128}$"
# Tool-level auth is honoured by exactly these methods: zip_runtime renders the
# generated identity client, byoc gets the declaration (IAM + env) for its own code.
TOOL_AUTH_METHODS = ("zip_runtime", "byoc")
# Acting modes implemented today; the schema accepts the others so a stored spec
# stays loadable, and request-time validation refuses them (identity_providers).
SUPPORTED_ACTING_MODES = ("as_agent", "as_user")


class ApiKeyPlacement(BaseModel):
    """Where the runtime puts a fetched API key.

    The default renders ``Authorization: Bearer <key>``; any other header name
    sends the bare key (``x-api-key: <key>``), as does a query parameter.
    """

    in_: Literal["header", "query"] = Field(default="header", alias="in")
    name: str = Field(default="Authorization", min_length=1, max_length=128)

    # stored and echoed as {"in": ...} — the console's field name
    model_config = {"populate_by_name": True, "serialize_by_alias": True}


# legacy (earlier fork) flow → (kind, mode)
_LEGACY_FLOWS = {
    "M2M": ("oauth2", "as_agent"),
    "API_KEY": ("api_key", "as_agent"),
    "USER_FEDERATION": ("oauth2", "as_user"),
}


class ToolAuth(BaseModel):
    """Outbound auth for one tool, backed by a Connection (an AgentCore Identity
    credential provider in this workspace's token vault).

    ``connection`` names the credential provider (not its ARN). Whether it exists
    — and whether its kind matches ``kind`` — is validated at request time against
    the live vault (``services.identity_providers.validate_tool_auth``), not here:
    the valid name space lives in AWS, and a stored spec must keep validating
    after its Connection is deleted (the next save fails loudly instead).

    Declared on the schema on purpose: ``AgentSpec`` ignores unknown keys, so an
    undeclared ``auth`` would be dropped silently on every save.
    """

    connection: str = Field(pattern=CONNECTION_NAME_RE)
    kind: Literal["oauth2", "api_key"]
    mode: Literal["as_agent", "as_user", "obo"] = "as_agent"
    scopes: list[str] = Field(default_factory=list, max_length=32)
    audience: str | None = Field(default=None, max_length=512)
    # api_key only: key placement. None ⇒ Authorization: Bearer <key>.
    api_key: ApiKeyPlacement | None = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_shape(cls, data: Any) -> Any:
        """Accept the earlier fork's ``{provider, flow}`` vocabulary."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if "connection" not in data and "provider" in data:
            data["connection"] = data.pop("provider")
        flow = data.pop("flow", None)
        if flow in _LEGACY_FLOWS:
            kind, mode = _LEGACY_FLOWS[flow]
            data.setdefault("kind", kind)
            data.setdefault("mode", mode)
        data.pop("force_reauth", None)
        return data

    @model_validator(mode="after")
    def _kind_shape(self) -> "ToolAuth":
        if self.kind == "api_key":
            if self.scopes:
                raise ValueError("scopes apply to oauth2 Connections only")
            if self.audience:
                raise ValueError("audience applies to oauth2 Connections only")
            if self.mode != "as_agent":
                raise ValueError("an api_key Connection can only act as the agent")
        elif self.api_key is not None:
            raise ValueError("api_key placement applies to api_key Connections only")
        for scope in self.scopes:
            if not scope or len(scope) > 256:
                raise ValueError("each scope must be 1-256 characters")
        return self


class ToolRef(BaseModel):
    """Reference to a tool the agent may call.

    type=builtin → AgentCore builtin (code-interpreter / browser)
    type=gateway → MCP tool via the shared gateway (wired in phase 6)
    type=mcp     → remote MCP server URL
    type=rest    → plain HTTP API (config.url) called directly from the runtime;
                   carries ``auth`` when the API is protected
    """

    type: Literal["builtin", "gateway", "mcp", "rest"]
    name: str
    config: dict[str, Any] = Field(default_factory=dict)
    # Tool-level outbound auth (rest/mcp only). type=gateway stays implicit: the
    # gateway authenticates its own targets (see routers/identity gateway targets).
    # Omitted from the dump when unset, so a stored spec without tool auth keeps
    # its exact pre-identity shape.
    auth: ToolAuth | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def _gateway_tool_list(self) -> "ToolRef":
        # type=gateway may carry ``config.tools``: the exact MCP tool names this
        # attachment may call (the record's declared tools, optionally narrowed).
        # Absent = legacy spec → the record's own ``<name>___*`` target scope.
        if self.type != "gateway" or "tools" not in self.config:
            return self
        tools = self.config["tools"]
        if (
            not isinstance(tools, list)
            or not 1 <= len(tools) <= MAX_GATEWAY_TOOLS
            or not all(isinstance(t, str) and _GATEWAY_TOOL_RE.match(t) for t in tools)
            or len(set(tools)) != len(tools)
        ):
            raise ValueError(
                f"gateway tool {self.name!r}: config.tools must be 1–{MAX_GATEWAY_TOOLS} "
                "distinct MCP tool names ([A-Za-z0-9_.-], ≤ 128 characters)"
            )
        return self


class KnowledgeBaseRef(BaseModel):
    """Managed Knowledge Base mounted on the agent via the shared KB gateway.

    name/description are denormalized at selection time — they feed the system
    prompt and detail views without a Bedrock round-trip.
    """

    kb_id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9]+$")
    name: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=1000)


class GuardrailConfig(BaseModel):
    """PII protection applied by the platform on both ends of a turn (T12).

    Off by default and independent of the creation method: the screen runs in the
    platform's invoke chain (`services/guardrail.py`), not inside the agent, so it
    covers a managed Harness and BYOC code alike. `anonymize` masks the entities and
    carries on; `block` refuses the turn with `guardrail.blocked`.
    """

    enabled: bool = False
    mode: Literal["anonymize", "block"] = "anonymize"
class AgentContextSource(BaseModel):
    """One data source an Agent Context reads with the CALLER's credentials (a
    connection without a data access role), so the agent's role needs read on it
    (design: hybrid source grants). Server-owned: the save path resolves it from AWS
    (`aws_context.bind_agent_context`) and replaces whatever a client sent."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["knowledge_base", "glue_database"]
    # the knowledge base's ARN, or the Glue database's ARN
    arn: str = Field(min_length=1, max_length=2048, pattern=r"^arn:aws[a-z-]*:(bedrock|glue):")
    # glue_database: the S3 prefixes its tables live under (s3://bucket/prefix/)
    s3_locations: list[str] = Field(default_factory=list, max_length=50)


class AgentContextRef(BaseModel):
    """The AWS Context Agent Context this agent reads (GLOSSARY.md), with its own
    execution role (ADR 0003) — in the workspace's account and region only.

    ``name`` is denormalized at selection time for the prompt and the detail view
    (the save path refreshes it from AWS); AWS Context is addressed by
    ``agent_context_id`` only. ``tools`` are the AWS Context read operations the
    model may call (``agent_context_support.READ_TOOLS``); IAM carries every read
    action, because agentic retrieval itself runs them as the caller.
    """

    model_config = ConfigDict(extra="forbid")

    agent_context_id: str = Field(min_length=1, max_length=180, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    via: Literal["direct", "gateway"] | None = Field(default=None, exclude_if=lambda v: v is None)
    # Reconstructed on save from the administrator's workspace binding.
    gateway_id: str | None = Field(
        default=None, pattern=r"^[a-z0-9-]+-[a-z0-9]{10}$", max_length=128,
        exclude_if=lambda v: v is None,
    )
    name: str = Field(default="", max_length=256)
    tools: list[Literal[
        "AgenticRetrieveStream", "SearchAgentContext", "TraverseAgentContext", "ExecuteSql",
        "AgenticRetrieve"
    ]] = Field(default_factory=lambda: [agent_context_support.DEFAULT_TOOL], min_length=1)

    # Server-owned (design: hybrid source grants), resolved at save from the Agent
    # Context's connections: the sources the agent's role must read, and why any other
    # connection got no grant (a data access role reads it, or it is not supported).
    sources: list[AgentContextSource] = Field(
        default_factory=list, max_length=20, exclude_if=lambda v: not v)
    skipped: list[str] = Field(default_factory=list, max_length=20, exclude_if=lambda v: not v)

    @field_validator("tools")
    @classmethod
    def _unique_in_order(cls, value: list[str]) -> list[str]:
        return [name for name in agent_context_support.GATEWAY_TOOLS if name in set(value)]


class ContextLayerRef(BaseModel):
    """One namespace of the workspace's connected COA context layer.

    ``namespace_name`` is denormalized at selection time for the prompt and the
    detail view; COA itself is addressed by ``namespace_id`` only. Which COA
    deployment answers is the workspace's (``context_layers``), never the spec's.
    """

    namespace_id: str = Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
    )
    namespace_name: str = Field(default="", max_length=256)
    # How the agent reaches COA: "direct" (the default) or "gateway", the workspace's
    # managed COA gateway with the member's pool JWT (services/context_layer_gateway).
    # Serialized only when "gateway", so every direct spec stored before or after this
    # field existed — and everything derived from it — stays byte-identical.
    via: Literal["direct", "gateway"] = Field(
        default="direct", exclude_if=lambda v: v == context_layer_support.VIA_DIRECT
    )
    # Deploy time only, gateway mode on a Strands runtime: the managed gateway's MCP URL
    # the template bakes (``context_layer.expanded_spec`` →
    # ``context_layer_support.bind_gateway_url``). Private, so it is never serialized
    # (stored specs, snapshots and API answers keep the ref only) and never settable
    # by a client: the URL the member's JWT goes to is always the ledger's.
    _gateway_url: str = PrivateAttr(default="")


class MemoryConfig(BaseModel):
    short_term: bool = True
    long_term: bool = False
    # Per-agent AgentCore Memory selection. None ⇒ the workspace's shared
    # bootstrap memory (every spec written before this field existed reads back
    # that way). Ids follow the AgentCore `{name}-{suffix}` shape.
    memory_id: str | None = Field(
        default=None, max_length=128, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$"
    )


class A2ASkill(BaseModel):
    """One AgentCard skill advertised by an A2A-protocol agent.

    Becomes both the A2A server's served card content and the Registry
    record's card `skills` entry — the routing surface other agents match on.
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    tags: list[str] = Field(default_factory=list, max_length=10)


# AgentCore filesystemConfigurations mount-path contract: exactly one level under
# /mnt, 6-200 chars (see task research: runtime-filesystem-configurations).
MOUNT_PATH_RE = r"^/mnt/[a-zA-Z0-9._-]+/?$"

_S3_FILES_AP_RE = re.compile(
    r"^arn:aws[\w-]*:s3files:[^:]+:\d{12}:file-system/[^/]+/access-point/.+$"
)
_EFS_AP_RE = re.compile(
    r"^arn:aws[\w-]*:elasticfilesystem:[^:]+:\d{12}:access-point/.+$"
)


class SessionStorageFs(BaseModel):
    """Managed session storage (Preview) — per-session, reset on version update."""

    mount_path: str = Field(
        default="/mnt/workspace", pattern=MOUNT_PATH_RE, min_length=6, max_length=200
    )


class ByoMount(BaseModel):
    """Bring-your-own mount: an S3 Files or EFS access point."""

    access_point_arn: str = Field(min_length=20, max_length=2048)
    mount_path: str = Field(pattern=MOUNT_PATH_RE, min_length=6, max_length=200)


# a storage catalog id (`models/storage.STORAGE_ID_PATTERN`): `datasets`, `skills-lib`
STORAGE_ID_RE = r"^[a-z0-9][a-z0-9-]{1,31}$"
# S3 Files + EFS mounts together (catalog + inline), leaving one of AgentCore's five
# filesystemConfigurations for session storage (storage-mounts §4.2). The proposal lists
# of the architect (S3 Files / EFS only) are bounded by it; `FilesystemConfig` itself
# counts every entry (session storage and S3 buckets included) against the AWS limit.
MAX_BYO_MOUNTS = 4
MAX_FILESYSTEM_ENTRIES = 5

# `s3bucket` catalog entries: the bucket is an existing S3 bucket prefix (no catalog
# prefix may carry an IAM wildcard or the session token — the platform adds the latter)
BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
BUCKET_OWNER_RE = re.compile(r"^\d{12}$")
BUCKET_REGION_RE = re.compile(r"^([a-z]+-){2,3}\d+$")


class StorageMountRef(BaseModel):
    """A mount of a storage catalog entry (storage-mounts §4.2): the entry's id, where
    it appears, and read-only or read-write (D-1: read-only by default; at most the
    entry's `max_mode`).

    ``kind`` and ``access_point_arn`` are the catalog entry's, stamped by the server when
    the spec is stored (`services/storage_mounts.normalize_spec_storage`) so the deployers
    map the reference without a catalog read; whatever a client sends there is replaced,
    and promotion re-stamps them from the target workspace's entry. An ``s3bucket`` entry
    carries ``bucket`` / ``prefix`` / ``scope`` / ``bucket_owner`` / ``bucket_region`` /
    ``kms_key_arn`` instead of an access point, stamped the same way."""

    model_config = {"extra": "forbid"}

    storage_id: str = Field(pattern=STORAGE_ID_RE)
    # default `/mnt/<storage_id>`
    mount_path: str = Field(default="", max_length=200)
    mode: Literal["ro", "rw"] = "ro"
    kind: Literal["s3files", "efs", "s3bucket"] | None = None
    access_point_arn: str | None = Field(default=None, max_length=2048)
    # `s3bucket` only (stamped from the catalog entry)
    bucket: str | None = Field(default=None, max_length=63)
    prefix: str | None = Field(default=None, max_length=1024)
    scope: Literal["per_session", "shared"] | None = None
    bucket_owner: str | None = Field(default=None, max_length=12)
    bucket_region: str | None = Field(default=None, max_length=32)
    kms_key_arn: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def _path(self) -> "StorageMountRef":
        if not self.mount_path:
            self.mount_path = f"/mnt/{self.storage_id}"
        if not re.match(MOUNT_PATH_RE, self.mount_path) or len(self.mount_path) < 6:
            raise ValueError(f"'{self.mount_path}' is not a mount path (/mnt/<name>)")
        if self.access_point_arn and self.kind in ("s3files", "efs"):
            shape = _S3_FILES_AP_RE if self.kind == "s3files" else _EFS_AP_RE
            if not shape.match(self.access_point_arn):
                raise ValueError(
                    f"'{self.access_point_arn}' is not an {self.kind} access point ARN"
                )
        if self.kind == "s3bucket":
            if self.bucket and not BUCKET_NAME_RE.match(self.bucket):
                raise ValueError(f"'{self.bucket}' is not an S3 bucket name")
            if self.bucket_owner and not BUCKET_OWNER_RE.match(self.bucket_owner):
                raise ValueError("bucket_owner must be a 12-digit account id")
            if self.bucket_region and not BUCKET_REGION_RE.match(self.bucket_region):
                raise ValueError(f"'{self.bucket_region}' is not a region")
        return self

    @property
    def resolved(self) -> bool:
        if self.kind == "s3bucket":
            return bool(self.bucket and self.scope)
        return bool(self.kind and self.access_point_arn)


_PROJECT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class OutputsFs(BaseModel):
    """The session output folder (task 11-23-s3mount-p2): a per-session, always
    read-write ``s3BucketMount`` on the workspace's agent-files bucket at
    ``projects/<project>/agents/<agent id>/sessions/{runtimeSessionId}/``. The person
    who chatted downloads what the agent wrote there from the chat's Files tab, for 30
    days (a lifecycle rule on the bucket).

    Not a catalog entry: every member may turn it on. ``bucket`` and ``project_key``
    are server-stamped when the spec is stored
    (`services/storage_mounts.normalize_outputs`) — whatever a client sends is
    replaced — so the deployers map and grant it without a workspace read."""

    model_config = {"extra": "forbid"}

    mount_path: str = Field(
        default=OUTPUTS_DEFAULT_PATH, pattern=MOUNT_PATH_RE, min_length=6, max_length=200
    )
    bucket: str | None = Field(default=None, max_length=63)
    project_key: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _stamped(self) -> "OutputsFs":
        if self.bucket and not BUCKET_NAME_RE.match(self.bucket):
            raise ValueError(f"'{self.bucket}' is not an S3 bucket name")
        if self.project_key and not _PROJECT_KEY_RE.match(self.project_key):
            raise ValueError("project_key is a project id (or 'shared')")
        return self

    @property
    def resolved(self) -> bool:
        return bool(self.bucket and self.project_key)


class VpcNetwork(BaseModel):
    """Inline networkModeConfig for networkMode=VPC — the legacy shape (design §12.3).

    Kept so an older client's submission (and a stored snapshot) still parses; the
    ledger holds `NetworkProfileRef` instead (startup turns inline specs into
    `legacy-<hash8>` profiles, §12.10)."""

    subnets: list[str] = Field(min_length=1, max_length=8)
    security_groups: list[str] = Field(min_length=1, max_length=5)


# `np-<hex>` for a profile created in the console, `legacy-<hash8>` for one the
# startup migration made (models/network.py)
NETWORK_PROFILE_ID_RE = r"^[a-z0-9][a-z0-9-]{1,31}$"


class NetworkProfileRef(BaseModel):
    """networkMode=VPC through a workspace network profile; the deployer resolves it
    to subnets + security groups (`services/network_profiles.resolve_vpc`)."""

    model_config = {"extra": "forbid"}

    profile_id: str = Field(pattern=NETWORK_PROFILE_ID_RE)


# null = PUBLIC; {profile_id} = a network profile; {subnets, security_groups} = legacy
AgentNetwork = NetworkProfileRef | VpcNetwork


# Methods whose runtime mounts BYO file systems (S3 Files / EFS; design
# storage-mounts §3). Every method is listed: the request shapes are in the service
# model for CreateAgentRuntime (zip / studio / container / BYOC) and for
# CreateHarness's backing-runtime environment (storage-mounts §1.5), while the live
# behaviour probes (§3.1 P1–P5, `scripts/probe_storage_mounts.py`) are still to run.
# A method a probe refutes leaves this set, with its reason in
# `BYO_MOUNT_UNSUPPORTED`, and is refused with that reason again.
BYO_MOUNT_METHODS = frozenset({"container", "zip_runtime", "studio", "byoc", "harness"})
# method → why a BYO mount is refused there (the probe conclusion); empty today
BYO_MOUNT_UNSUPPORTED: dict[str, str] = {}
# method → why an `s3bucket` catalog mount (AgentCore `s3BucketMount`) is refused there.
# Probe P3 (2026-11-23, us-west-2): CreateHarness accepts the entry, but the backing
# runtime fails CREATE_FAILED ("Each filesystemConfigurations entry must specify exactly
# one of …") — the harness service drops the member when it forwards the list. A
# re-probe that passes lifts the refusal by deleting the row.
BUCKET_MOUNT_UNSUPPORTED: dict[str, str] = {
    "harness": (
        "AgentCore's managed Harness does not forward S3 bucket mounts to its backing "
        "runtime (it fails CREATE_FAILED, probed 2026-11-23) — use a Runtime method "
        "(zip_runtime, container, byoc)"
    ),
}
# method → why an *endpoint mount* is refused there. An endpoint mount is an S3 Files /
# EFS access point mounted through the service's regional endpoint from a PUBLIC agent
# on Runtime platform V2 (AgentCore Preview, 2026-11); a *VPC mount* reaches it through
# mount targets from an agent in a VPC (GLOSSARY.md). Empty: every method of
# BYO_MOUNT_METHODS takes one — live probe `scripts/probe_endpoint_mounts.py`, 2026-12-01:
# a zip runtime and a Harness (its backing runtime is V2 / PUBLIC with both entries) read
# and write EFS and S3 Files access points whose file systems have no mount target.
ENDPOINT_MOUNT_UNSUPPORTED: dict[str, str] = {}


def endpoint_mount_refusal(method: str, platform_version: str | None) -> str | None:
    """Why an agent of ``method`` on ``platform_version`` (its ``runtime_config``; None =
    unset) cannot take an endpoint mount, or None when it can. AgentCore mounts an access
    point over its regional endpoint only on platform V2: a V1 runtime is refused, and an
    agent without an explicit Runtime platform (a legacy spec, which keeps whatever AWS
    gave it) is refused too rather than guessed. The Harness has no platform setting of
    its own; its backing runtime's platform is AWS's."""
    if method in ENDPOINT_MOUNT_UNSUPPORTED:
        return ENDPOINT_MOUNT_UNSUPPORTED[method]
    if method == "harness":
        return None
    if platform_version == "V2":
        return None
    if platform_version == "V1":
        return "they need Runtime platform version V2 and this agent runs on V1"
    return "they need Runtime platform version V2 and this agent has no Runtime platform set"


class FilesystemConfig(BaseModel):
    """AgentCore Runtime filesystemConfigurations (≤1 session, ≤2 inline s3, ≤2 inline
    efs, ≤4 BYO mounts in all counting catalog references).

    session_storage defaults ON; an explicit JSON null disables it. BYO mounts need a
    method of `BYO_MOUNT_METHODS`. An S3 Files / EFS mount of an agent in a VPC (its
    network profile, `AgentSpec.network`) is a VPC mount; without a network it is an
    endpoint mount, which needs Runtime platform V2 (`endpoint_mount_refusal`).

    Managed session storage and the session output folder (`outputs`, an S3 bucket
    mount) are independent: either, both or neither may be on (AgentCore lets the
    mount types be combined), and each takes one of the five entries. The two field
    names and their defaults are frozen: stored specs, snapshots and the Strands golden
    fixtures all spell them this way.
    """

    session_storage: SessionStorageFs | None = Field(default_factory=SessionStorageFs)
    s3_files: list[ByoMount] = Field(default_factory=list, max_length=2)
    efs: list[ByoMount] = Field(default_factory=list, max_length=2)
    # storage catalog references (storage-mounts §4.2); the inline lists above are the
    # legacy shape, still accepted
    mounts: list[StorageMountRef] = Field(default_factory=list,
                                          max_length=MAX_FILESYSTEM_ENTRIES)
    # the per-session output folder (null = off, the default); counts as one entry
    outputs: OutputsFs | None = None

    @property
    def byo(self) -> bool:
        return bool(self.s3_files or self.efs or self.mounts)

    @property
    def needs_vpc(self) -> bool:
        """Whether a mount rides NFS (S3 Files / EFS, inline or catalog): a VPC mount in
        a VPC, an endpoint mount on PUBLIC (platform V2 only). The name predates
        endpoint mounts. An S3 bucket mount is neither; a reference not yet stamped
        (kind unknown) is checked once it is — by the storage preflight and the stored
        spec's own validation."""
        return bool(self.s3_files or self.efs
                    or any(m.kind in ("s3files", "efs") for m in self.mounts))

    def bucket_mounts(self) -> list[StorageMountRef]:
        """The catalog mounts of kind ``s3bucket`` (stamped or not)."""
        return [m for m in self.mounts if m.kind == "s3bucket"]

    def byo_mounts(self) -> list[tuple[str, ByoMount]]:
        """``(kind, mount)`` for every inline BYO mount, ``kind`` ∈ {s3files, efs}."""
        return [*(("s3files", m) for m in self.s3_files), *(("efs", m) for m in self.efs)]

    def catalog_mounts(self) -> list[tuple[str, StorageMountRef]]:
        """``(kind, mount)`` for every resolved catalog mount (``mount.mode`` set)."""
        return [(m.kind, m) for m in self.mounts if m.resolved and m.kind]

    @model_validator(mode="after")
    def _check(self) -> "FilesystemConfig":
        # every filesystemConfigurations entry counts against AgentCore's limit of five
        limit = MAX_FILESYSTEM_ENTRIES - (1 if self.session_storage else 0)
        outputs = 1 if self.outputs else 0
        if len(self.s3_files) + len(self.efs) + len(self.mounts) + outputs > limit:
            raise ValueError(
                f"at most {limit} S3 Files / EFS / S3 bucket mounts per agent"
                + (" (plus session storage)" if self.session_storage else "")
                + (" including the session output folder" if outputs else "")
            )
        if len({m.storage_id for m in self.mounts}) != len(self.mounts):
            raise ValueError("a storage entry is mounted once per agent")
        paths = [m.mount_path.rstrip("/") for m in (*self.s3_files, *self.efs, *self.mounts)]
        if self.session_storage:
            paths.append(self.session_storage.mount_path.rstrip("/"))
        if self.outputs:
            paths.append(self.outputs.mount_path.rstrip("/"))
        if len(paths) != len(set(paths)):
            raise ValueError("filesystem mount paths must be unique")
        for mount in self.s3_files:
            if not _S3_FILES_AP_RE.match(mount.access_point_arn):
                raise ValueError(
                    f"'{mount.access_point_arn}' is not an S3 Files access point ARN"
                )
        for mount in self.efs:
            if not _EFS_AP_RE.match(mount.access_point_arn):
                raise ValueError(
                    f"'{mount.access_point_arn}' is not an EFS access point ARN"
                )
        return self


# HarnessAllowedTool from the bedrock-agentcore-control service model (2023-06-05):
# pattern ``\*|@?[^/]+(/[^/]+)?``, length 1–64.
_ALLOWED_TOOL_RE = re.compile(r"^(\*|@?[^/]+(/[^/]+)?)$")
_GATEWAY_TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
MAX_GATEWAY_TOOLS = 250
ALLOWED_TOOL_MAX_LEN = 64

# ── BYOC (bring your own code) ──────────────────────────────────────────────

# What the uploaded/BYO artifact is. code_zip → direct-code Runtime
# (codeConfiguration); container_source → CodeBuild → ECR → Runtime;
# container_image → an existing private-ECR image, no build.
ByocArtifactKind = Literal["code_zip", "container_source", "container_image"]

# AgentManagedRuntimeType members the console offers (the service model also
# carries PYTHON_3_14/NODE_22; Python-only here because requirements resolution
# targets CPython wheels).
ByocPythonVersion = Literal["PYTHON_3_10", "PYTHON_3_11", "PYTHON_3_12", "PYTHON_3_13"]

# Ceiling for ``ByocConfig.allowed_models`` — each entry becomes one or two ARNs
# in the execution role's bedrock:InvokeModel statement, so the bound is an IAM
# policy-size sanity cap, not a model catalogue.
BYOC_ALLOWED_MODELS_MAX = 20
INFERENCE_PROFILE_PREFIXES = (
    "global.", "us.", "eu.", "apac.", "us-gov.", "jp.", "au.", "ca.",
)
_BYOC_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]*$")
_BYOC_MODEL_ARN_RE = re.compile(
    r"^arn:aws(?:-cn|-us-gov)?:bedrock:[a-z0-9-]+:(?P<account>\d{12})?:"
    r"(?P<kind>foundation-model|inference-profile)/(?P<id>[A-Za-z0-9][A-Za-z0-9.:-]*)$"
)


def byoc_model_target(model_id: str) -> tuple[str, str]:
    """Validate a literal BYOC model selection and return (resource type, id).

    Custom identifiers remain usable without catalog lookup, but can never
    insert IAM wildcards. Profile targets must be derivable from a system
    inference-profile id; application profiles require a separate live lookup.
    """
    if model_id.startswith("arn:"):
        match = _BYOC_MODEL_ARN_RE.fullmatch(model_id)
        if match is None or (
            match["kind"] == "foundation-model" and match["account"] is not None
        ):
            raise ValueError(
                "BYOC models must be literal model IDs, foundation-model ARNs, "
                "or system inference-profile ARNs"
            )
        kind, target = match["kind"], match["id"]
    else:
        if _BYOC_MODEL_ID_RE.fullmatch(model_id) is None:
            raise ValueError("BYOC model IDs cannot contain wildcards, spaces, or IAM variables")
        target = model_id
        kind = (
            "inference-profile" if target.startswith(INFERENCE_PROFILE_PREFIXES)
            else "foundation-model"
        )
    if kind == "inference-profile":
        prefix = next((p for p in INFERENCE_PROFILE_PREFIXES if target.startswith(p)), "")
        if not prefix or len(target) == len(prefix):
            raise ValueError("BYOC inference profiles must use a global, us, eu, or apac model ID")
    return kind, target

# Private ECR in *some* account/region — the workspace match (this account, this
# region) is a resource check, done against the WorkspaceContext at request time,
# not here. Public registries (public.ecr.aws, docker.io) never match.
_PRIVATE_ECR_IMAGE_RE = re.compile(
    r"^(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com/"
    r"[a-z0-9._/-]+(:[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$"
)


def parse_ecr_image_uri(uri: str) -> tuple[str, str] | None:
    """(account_id, region) of a private-ECR image URI, or None if not one."""
    match = _PRIVATE_ECR_IMAGE_RE.match(uri)
    return (match.group(1), match.group(2)) if match else None


# AgentCore builtins a byoc spec may declare for IAM only (agent_iam grants
# the session actions; the member's code opens the session itself).
BYOC_BUILTIN_IAM_TOOLS = frozenset({"browser", "code-interpreter"})


def exact_model_ids(model_ids: list[str]) -> list[str]:
    """Literal Bedrock model ids or ARNs, trimmed and deduped, or ``ValueError`` naming
    the first that a role could not be scoped to."""
    cleaned = list(dict.fromkeys(model_id.strip() for model_id in model_ids))
    for model_id in cleaned:
        try:
            _, target = byoc_model_target(model_id)
        except ValueError:
            target = ""
        if "." not in target:
            raise ValueError(f"{model_id[:120]!r} is not an exact Bedrock model id")
    return cleaned


class ByocProvenance(BaseModel):
    """Who uploaded what — stamped by the SERVER from the stored upload manifest
    (or, for container_image, from the describe_images check), never taken from
    the client. Rendered on the agent detail page."""

    sha256: str = ""
    size_bytes: int = 0
    original_filename: str = Field(default="", max_length=255)
    uploaded_by: str = Field(default="", max_length=128)
    uploaded_at: str = Field(default="", max_length=64)
    # server-stamped by the byoc generate stage: ADOT found → instrumented launch (§17.3-1)
    adot_launcher: bool = False


class ByocConfig(BaseModel):
    """User-code deployment settings for method="byoc"."""

    artifact_kind: ByocArtifactKind
    # the staged zip (POST /api/agents/uploads) — code_zip / container_source
    upload_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    # an existing image — container_image only
    image_uri: str | None = Field(default=None, max_length=512)
    # code_zip only: must exist at the zip root (or the single top-level dir)
    entrypoint: str = Field(default="main.py", max_length=255)
    python_version: ByocPythonVersion = "PYTHON_3_13"
    # code_zip: resolve requirements.txt in the zip for linux/aarch64 at package
    # time (skipped when the zip has none). Never executes user code.
    install_requirements: bool = True
    # Documentation-only in v1: both values send {"prompt", "actor_id"}; "raw"
    # merely acknowledges the contract warning in the console. No payload mapper.
    invoke_contract: Literal["launchpad_prompt", "raw"] = "launchpad_prompt"
    # Every Bedrock model this agent's code may invoke (foundation-model or
    # inference-profile ids, or their supported ARNs). Custom ids are checked
    # for literal IAM-safe shape, without requiring a catalog match. The
    # execution role's bedrock:InvokeModel statement covers the
    # union; entry [0] is the PRIMARY model (= spec.model_id, injected as env
    # MODEL_ID). None ⇒ [spec.model_id] — every spec written before this field
    # existed reads back unchanged.
    allowed_models: list[str] | None = Field(default=None, min_length=1,
                                             max_length=BYOC_ALLOWED_MODELS_MAX)
    provenance: ByocProvenance | None = None

    @model_validator(mode="after")
    def _allowed_models_shape(self) -> "ByocConfig":
        if self.allowed_models is None:
            return self
        cleaned = [model_id.strip() for model_id in self.allowed_models]
        if any(not model_id for model_id in cleaned):
            raise ValueError("allowed_models entries cannot be empty")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("allowed_models entries must be unique")
        for model_id in cleaned:
            byoc_model_target(model_id)
        self.allowed_models = cleaned
        return self

    @model_validator(mode="after")
    def _artifact_inputs(self) -> "ByocConfig":
        if self.artifact_kind in ("code_zip", "container_source"):
            if not self.upload_id:
                raise ValueError(
                    f"byoc artifact_kind={self.artifact_kind} requires upload_id "
                    "(upload the zip via POST /api/agents/uploads first)"
                )
            if self.image_uri:
                raise ValueError("image_uri applies to artifact_kind=container_image only")
        else:  # container_image
            if not self.image_uri:
                raise ValueError("byoc artifact_kind=container_image requires image_uri")
            if self.upload_id:
                raise ValueError("upload_id applies to the zip artifact kinds only")
            if parse_ecr_image_uri(self.image_uri) is None:
                raise ValueError(
                    "image_uri must be a private ECR image in this account "
                    "(<account>.dkr.ecr.<region>.amazonaws.com/<repo>:<tag>); "
                    "public registries are refused"
                )
        if self.artifact_kind == "code_zip":
            entry = self.entrypoint
            if not entry.endswith(".py") or entry.startswith("/") or ".." in entry:
                raise ValueError("entrypoint must be a relative .py path inside the zip")
        return self


# A Gateway target name (AWS: `([0-9a-zA-Z][-]?){1,100}`), without a trailing
# hyphen: it prefixes every tool the target exposes (`<target>___<tool>`).
MCP_TARGET_NAME_RE = r"^[a-zA-Z0-9](?:-?[a-zA-Z0-9]){0,99}$"


MCP_STDIO_ARGS_MAX = 32


class McpStdioWrapper(BaseModel):
    """A stdio-only MCP server, run behind the platform's streamable-HTTP bridge
    (``samples/mcp_stdio_bridge/``). code_zip only: the deployer adds the bridge
    to the bundle and starts ``command args…`` as its subprocess — no shell, so
    the parts are passed exactly as given.

    ``base`` picks the runtime the command needs: ``python`` stays on the
    managed Python runtime; ``node`` builds an image from the bridge's Node
    base image (CodeBuild) and deploys it as a container.
    """

    command: str = Field(min_length=1, max_length=255, pattern=r"^[^\s\x00]+$")
    args: list[str] = Field(default_factory=list, max_length=MCP_STDIO_ARGS_MAX)
    base: Literal["python", "node"] = "python"

    @field_validator("args")
    @classmethod
    def _args_shape(cls, value: list[str]) -> list[str]:
        for arg in value:
            if len(arg) > 1024 or "\x00" in arg or "\n" in arg:
                raise ValueError(
                    "stdio_wrapper.args entries must be single-line and at most 1024 chars"
                )
        return value

    def argv(self) -> list[str]:
        return [self.command, *self.args]

    @property
    def builds_image(self) -> bool:
        """The managed runtime is Python only: a Node server ships as an image
        built in the workspace ECR repo (and its role needs the ECR pull)."""
        return self.base == "node"


class McpServerConfig(BaseModel):
    """A BYOC artifact hosted as an MCP server (``protocol="mcp"``).

    The artifact serves streamable HTTP on ``0.0.0.0:8000/mcp`` — itself, or,
    with ``stdio_wrapper``, through the platform bridge around a stdio server.
    The deploy pipeline gives the runtime its own inbound Cognito client (JWT),
    an OAuth2 provider for that client and a target on the workspace Gateway,
    so agents reach the tools through the Gateway as ``<target_name>___<tool>``.
    """

    target_name: str = Field(min_length=1, max_length=100, pattern=MCP_TARGET_NAME_RE)
    # None = the artifact serves streamable HTTP itself (every spec written
    # before this field existed)
    stdio_wrapper: McpStdioWrapper | None = None
    # Server-owned: stamped by the deploy pipeline (services/mcp_servers.py),
    # never taken from the client — the console only renders them back.
    client_id: str | None = Field(default=None, max_length=128)
    provider_arn: str | None = Field(default=None, max_length=512)
    target_id: str | None = Field(default=None, max_length=64)


class AgentSpec(BaseModel):
    # a job or promotion error quotes str(ValidationError), whose input shows env values
    model_config = ConfigDict(hide_input_in_errors=True)

    # The immutable slug — it names every AWS resource the agent owns.
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{2,47}$")
    # Human-facing label (any Unicode, e.g. Chinese). Stored in the JSON spec only —
    # no ledger column and never sent to AWS — and, unlike ``name``, editable on
    # redeploy. Whitespace is trimmed; blank reads back as None (display falls
    # back to ``name``).
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    # The business project a NEW agent is filed under (services/agent_project): when
    # omitted, the request's project (X-Project). Request-only — excluded from every
    # dump, so it is never stored in the spec, and ignored on redeploy (an agent keeps
    # its project).
    project_id: str | None = Field(default=None, max_length=32, exclude=True)
    method: Method
    # None preserves old dumps and means no explicit change, NOT consumption.
    # Genuine new Runtime agents get V2/consumption at create_deployment, before
    # their snapshot is recorded; parsing a legacy spec never upgrades it.
    runtime_config: RuntimeConfig | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    model_id: str = Field(default_factory=agent_default_model_id)
    # Defaults to "bedrock" for BACKWARD COMPATIBILITY, not because it is the
    # preferred choice: agent specs are stored as JSON in the ledger and every
    # row written before this field existed is a Converse-API model. A "mantle"
    # default here would silently move all of them onto the Responses API on
    # their next re-publish. The Mantle default is a *form* default, applied by
    # the frontend wizard. Deliberately no cross-field validator against
    # model_id: custom ids are a first-class feature and the valid id space
    # cannot be enumerated from the account, so any check would be guesswork.
    # A wrong pairing surfaces as an AWS CREATE_FAILED + failureReason.
    model_source: ModelSource = "bedrock"
    # Per-model-call output ceiling (harness ``bedrockModelConfig.maxTokens``) and
    # reasoning effort (harness ``bedrockModelConfig.additionalParams``). Both are
    # harness-only and optional: every spec written before they existed reads back as
    # None and sends exactly the request it always did. Neither is a spend cap — the
    # harness loop is bounded separately by ``max_iterations`` / ``timeout_seconds``.
    max_tokens: int | None = Field(default=None, ge=1, le=MAX_TOKENS_CEILING)
    reasoning_effort: ReasoningEffort | None = None
    # Consumed by the container method only. The single-valued default is what
    # makes a future second SDK cheap: every container spec already on disk —
    # including those written before this field existed — reads back as the
    # Claude Agent SDK instead of being ambiguous.
    agent_sdk: AgentSdk = "claude_agent_sdk"
    # Non-empty for every method except byoc (enforced in _byoc_constraints):
    # BYOC code carries its own prompt — the platform has no template to put one in.
    system_prompt: str = Field(default="", max_length=20000)
    # Durable production defaults applied by experiment promotion. Config
    # bundles may override these per request while an A/B test is active.
    tool_description_overrides: dict[str, str] = Field(
        default_factory=dict, max_length=100
    )
    tools: list[ToolRef] = Field(default_factory=list)
    # Platform-owned local tool sets inlined into the generated agent (zip_runtime
    # only in v1). Rendered from this field at *generation* time — never
    # materialized into spec.code/code_bundle, because either of those flips
    # experiment_capability to "custom-source-unverified".
    toolkits: list[Toolkit] = Field(default_factory=list, max_length=2)
    strands_harness: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    refund_workshop: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    skills: list[str] = Field(default_factory=list)
    # Native Harness capabilities are opt-in, independently of ToolConfig attachments.
    native_tools: list[Literal["shell", "file_operations"]] = Field(
        default_factory=list, max_length=2
    )
    # Harness ``allowedTools`` patterns (harness method only; the other methods ignore
    # it). None derives access from final attachments, Skills and native_tools.
    # An explicit list overrides derivation, including "*" and the empty list.
    # Pattern per the service model: ``*`` or ``@?[^/]+(/[^/]+)?``, ≤ 64 chars.
    allowed_tools: list[str] | None = Field(default=None, max_length=50)
    # extra pip requirements for zip_runtime/studio agents (on top of the template base set)
    requirements: list[str] = Field(default_factory=list)
    # pre-generated agent code (studio method) — bypasses the strands template
    code: str | None = Field(default=None, max_length=200000)
    # multi-file agent source (harness conversion) — relpath → content; must
    # contain main.py, which becomes the runtime entrypoint
    code_bundle: dict[str, str] | None = None
    # provenance of a harness→runtime conversion: {agent_id, agent_name, harness_arn}
    source_harness: dict[str, str] | None = None
    # the source Harness's own dependency ranges (`name[extras] <specifiers>`), kept
    # beside the pins conversion resolved from them, so a rebuild whose pins no longer
    # lock against the platform re-resolves from the Harness's floors (#300). Stored
    # only when set: an older spec dumps exactly as before (V3's no-new-field rule)
    requirement_ranges: list[str] | None = Field(default=None, exclude_if=lambda v: v is None)
    # per-capability wiring outcome of a conversion (memory/kb_gateway/…) — UI renders it
    conversion_notes: dict[str, str] | None = None
    # the graph {nodes, edges, graphMode} of an agent built on the retired Strands Studio
    # canvas: kept as stored, and read to scope the execution role to the nodes' models
    studio_flow: dict[str, Any] | None = None
    # studio only: exact Bedrock model ids its stored code calls but does not show
    # (services/studio_agents.models), granted beside the ones that can be read from it
    allowed_models: list[str] | None = Field(
        default=None, min_length=1, max_length=BYOC_ALLOWED_MODELS_MAX,
        exclude_if=lambda v: v is None,
    )
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    guardrail: GuardrailConfig = Field(default_factory=GuardrailConfig)
    env: dict[str, str] = Field(default_factory=dict)
    max_iterations: int = Field(default=100, ge=1, le=100)
    timeout_seconds: int = Field(default=600, ge=10, le=3600)
    # AgentCore Runtime persistent storage. Session storage mounts on every method;
    # BYO mounts (S3 Files / EFS / catalog) on `BYO_MOUNT_METHODS`.
    filesystem: FilesystemConfig = Field(default_factory=FilesystemConfig)
    # VPC networking (design §12.3): None = PUBLIC, a profile reference, or the legacy
    # inline subnets/SGs. Mandatory whenever a BYO file system is mounted.
    network: AgentNetwork | None = Field(default=None, union_mode="left_to_right")
    # Managed KBs mounted on this agent. Two channels, picked by method:
    #   harness           → launchpad-kb-gw attached as an agentcore_gateway tool
    #                       (per-KB Retrieve + per-agent AgenticRetrieveStream)
    #   zip_runtime /      → a kb_search tool baked into the generated code that
    #   container            calls bedrock-agent-runtime:Retrieve with the runtime
    #                        execution role (no gateway, single-shot retrieval)
    # See app/templates/kb_support.py and .trellis/spec/launchpad/managed-kb.md.
    knowledge_bases: list[KnowledgeBaseRef] = Field(default_factory=list, max_length=10)
    # Runtime service protocol. "a2a" deploys a standard A2A JSON-RPC server
    # (port 9000, serverProtocol=A2A) — zip_runtime only in v1. "mcp" hosts a
    # BYOC artifact as an MCP server (port 8000 /mcp, serverProtocol=MCP) wired
    # to the workspace Gateway — byoc only, settings in ``mcp``.
    protocol: Literal["http", "a2a", "mcp"] = "http"
    # MCP server settings — required iff protocol="mcp"
    mcp: McpServerConfig | None = None
    # AgentCard skills served by the A2A server and published to the Registry
    a2a_skills: list[A2ASkill] = Field(default_factory=list, max_length=20)
    # The COA namespace this agent reads governed context from, as the invoking
    # member (harness + HTTP zip_runtime; see app/templates/context_layer_support.py).
    # Omitted from the dump when unset, so every other stored spec keeps its shape.
    context_layer: ContextLayerRef | None = Field(default=None, exclude_if=lambda v: v is None)
    # The AWS Context Agent Context this agent reads with its own execution role (harness,
    # HTTP zip_runtime and container; app/templates/agent_context_support.py). Exclusive
    # with the legacy COA ``context_layer``; omitted from the dump when unset.
    agent_context: AgentContextRef | None = Field(default=None, exclude_if=lambda v: v is None)
    # Bring-your-own-code settings — required iff method="byoc"
    byoc: ByocConfig | None = None
    # Inbound authentication of this agent's Runtime. None = inherit the
    # workspace default (resolved at deploy time by
    # ``schemas.inbound_auth.resolve_inbound_auth``); an explicit value pins the
    # agent regardless of later workspace-default changes. The RESOLVED choice
    # is snapshotted onto the Agent row (``inbound_auth_mode`` /
    # ``inbound_auth_config``) by the deploy stage, so consumers never re-derive.
    inbound_auth: InboundAuth | None = None
    # ── Strands builder (design strands-builder SB-1; zip_runtime only) ──────────
    # All optional and left out of the stored spec while unset, so a spec written
    # before they existed dumps and renders byte-identically. Checked together in
    # ``schemas.strands_builder.check_builder_fields``.
    # curated strands-agents-tools; selecting any replaces the template's own
    # calculator / current_utc_time, as a toolkit does
    strands_tools: list[StrandsTool] = Field(
        default_factory=list, max_length=7, exclude_if=lambda v: not v
    )
    # per-tool settings, e.g. http_request.allowed_hosts (required for that tool)
    strands_tool_config: StrandsToolConfig | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # temperature / top_p / max_tokens / stop / extended thinking / prompt caching
    model_params: ModelParams | None = Field(default=None, exclude_if=lambda v: v is None)
    # None = the SDK default (sliding window of 40 messages)
    conversation: ConversationConfig | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # JSON Schema of a structured answer (``/v1`` ``structured``); the text answer stays
    output_schema: dict[str, Any] | None = Field(default=None, exclude_if=lambda v: v is None)
    # question / answer pairs appended to the system prompt as examples
    few_shot_examples: list[FewShotExample] = Field(
        default_factory=list, max_length=10, exclude_if=lambda v: not v
    )
    # ``{{name}}`` placeholders in the system prompt → default value. Resolved per
    # request from the invoke ``context``, then the runtime env, then this default;
    # an undeclared ``{{name}}`` stays literal text.
    prompt_variables: dict[str, str] = Field(
        default_factory=dict, max_length=20, exclude_if=lambda v: not v
    )
    # ── SB-2 (same rules) ──
    # other deployed agents of this project (or lent to it, §11.2) offered as tools;
    # their runtime ARNs are server-owned (``services.agent_tools``)
    agent_tools: list[AgentToolRef] = Field(
        default_factory=list, max_length=10, exclude_if=lambda v: not v
    )
    # Delegation (GLOSSARY.md): discover_agents + call_agent; zip_runtime / container,
    # protocol http. The allow-list's kind/arn are server-owned (services.delegation)
    delegation: Delegation | None = Field(default=None, exclude_if=lambda v: v is None)
    # Anthropic API / LiteLLM gateway instead of Bedrock; the key is an Identity
    # Connection, read by the runtime from the token vault
    model_provider: ModelProvider | None = Field(default=None, exclude_if=lambda v: v is None)
    # approval list, per-turn tool-call cap, masked tool-call log
    tool_hooks: ToolHooks | None = Field(default=None, exclude_if=lambda v: v is None)
    # throttling retry / backoff of model calls; None = the SDK default
    retry: RetryConfig | None = Field(default=None, exclude_if=lambda v: v is None)
    # ── SB-3 (same rules) ──
    # member-written @tool functions, packaged into the zip; one whose static check
    # has findings deploys only with an administrator's approval of that exact
    # version (``services.custom_tools``)
    custom_tools: list[CustomTool] = Field(
        default_factory=list, max_length=10, exclude_if=lambda v: not v
    )
    # python_repl / shell / file_write / use_aws — run only in the AgentCore Code
    # Interpreter sandbox, and only where the workspace's sandbox setting allows them
    sandbox_tools: list[SandboxTool] = Field(
        default_factory=list, max_length=4, exclude_if=lambda v: not v
    )
    # server-owned: the Code Interpreter those run in, stamped from the workspace's
    # sandbox setting by the deploy's generate stage (None = the AWS-managed one)
    code_interpreter_id: str | None = Field(
        default=None, pattern=CODE_INTERPRETER_ID_RE, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def _runtime_config_supported(self) -> "AgentSpec":
        if self.runtime_config is not None and self.method not in RUNTIME_CONFIG_METHODS:
            raise ValueError("runtime_config is supported only by Runtime-backed methods")
        if (
            self.runtime_config is not None
            and self.runtime_config.cpu_architecture != DEFAULT_CPU_ARCHITECTURE
            and self.method not in X86_METHODS
        ):
            raise ValueError(
                f"the {self.runtime_config.cpu_architecture} CPU architecture is supported "
                f"only by the byoc method — {self.method} builds for ARM64"
            )
        return self

    @model_validator(mode="after")
    def _strands_builder_fields(self) -> "AgentSpec":
        if self.refund_workshop:
            from app.services.refund_workshop import check_shape

            check_shape(self)
        if self.strands_harness and (
            self.method != "zip_runtime" or self.protocol != "http" or self.code or self.code_bundle
        ):
            raise ValueError("Strands Harness requires a generated HTTP ZIP runtime")
        check_builder_fields(self)
        return self

    @model_validator(mode="after")
    def _delegation_placement(self) -> "AgentSpec":
        check_delegation(self)
        return self

    @model_validator(mode="after")
    def _claude_sdk_default_model(self) -> "AgentSpec":
        # only when the caller named no model: an explicit id is the caller's call
        if self.method == "container" and "model_id" not in self.model_fields_set:
            self.model_id = claude_sdk_default_model_id()
        return self

    @model_validator(mode="after")
    def _inbound_auth_supported(self) -> "AgentSpec":
        """An explicit JWT choice is refused where no Runtime authorizer exists.

        The managed harness is invoked via InvokeHarness (SigV4) and A2A
        runtimes are called by other agents over SigV4 JSON-RPC — deploying
        either with a JWT authorizer would produce an agent the platform cannot
        invoke. Inheritance is handled separately: ``resolve_inbound_auth``
        quietly resolves these methods to IAM under a JWT workspace default.
        """
        if self.inbound_auth is None or self.inbound_auth.mode != "jwt":
            return self
        if self.method not in JWT_CAPABLE_METHODS:
            raise ValueError(
                f"inbound_auth mode 'jwt' is not supported by the {self.method} "
                "method — only Runtime-backed agents (zip_runtime, studio, "
                "container, byoc) can carry a JWT authorizer"
            )
        if self.protocol == "a2a":
            raise ValueError(
                "inbound_auth mode 'jwt' is not supported by protocol=a2a "
                "runtimes — A2A peers invoke over SigV4"
            )
        return self

    @field_validator("display_name", mode="before")
    @classmethod
    def _trim_display_name(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @model_validator(mode="after")
    def _byoc_constraints(self) -> "AgentSpec":
        """BYOC scope for v1 — and the non-byoc system_prompt floor.

        The platform does not generate BYOC code, so it cannot wire toolkits,
        skills, tools or knowledge bases into it — those are refused rather than
        silently ignored. ``system_prompt`` stays mandatory for every other
        method (it used to be ``min_length=1`` on the field; the floor moved here
        so BYOC — whose code owns its own prompt — can omit it).
        """
        if self.method != "byoc":
            if not self.system_prompt:
                raise ValueError("system_prompt must not be empty")
            if self.byoc is not None:
                raise ValueError("byoc settings apply to method='byoc' only")
            return self
        if self.byoc is None:
            raise ValueError("method='byoc' requires the byoc settings block")
        if self.protocol == "a2a":
            raise ValueError("byoc agents speak the HTTP or MCP runtime contract only")
        for field_name in ("toolkits", "skills", "knowledge_bases"):
            if getattr(self, field_name):
                raise ValueError(
                    f"{field_name} are not supported by the byoc method in v1 — "
                    "the platform does not generate this agent's code, so it "
                    "cannot wire them in; configure them inside your own code"
                )
        # byoc tools are declarations only — the platform never wires code into
        # a byoc artifact. Two shapes are accepted:
        #   * an entry carrying ``auth`` drives IAM grants + LAUNCHPAD_OUTBOUND_AUTH,
        #     and the member's own code performs the exchange;
        #   * a ``builtin`` entry (browser / code-interpreter) is a pure IAM
        #     declaration: the execution role gets the AgentCore session actions
        #     and the member's own code opens the session.
        # Anything else would ask the platform to wire code it does not generate.
        for tool in self.tools:
            if tool.type == "builtin" and tool.auth is None:
                if tool.name not in BYOC_BUILTIN_IAM_TOOLS:
                    raise ValueError(
                        f"byoc builtin tool {tool.name!r} is not supported — "
                        f"allowed: {sorted(BYOC_BUILTIN_IAM_TOOLS)}"
                    )
                if tool.config:
                    raise ValueError(
                        "byoc builtin tools are IAM declarations only — config is not used"
                    )
                continue
            if tool.auth is None:
                raise ValueError(
                    "tools are not supported by the byoc method in v1 unless they "
                    "carry an auth block or are a builtin IAM declaration "
                    "(browser / code-interpreter) — wire the tool itself inside your code"
                )
        if self.code or self.code_bundle:
            raise ValueError(
                "byoc deploys the uploaded artifact — code/code_bundle are not used"
            )
        if self.requirements:
            raise ValueError(
                "byoc resolves requirements.txt from inside the uploaded zip — "
                "spec.requirements is not used"
            )
        models = self.byoc.allowed_models
        if models is not None:
            # model_id is the PRIMARY model and must equal allowed_models[0]:
            # a client that sends only the list gets the first entry as primary;
            # a client that sends both gets its model_id moved to the front so
            # the two fields can never disagree about which model is primary.
            if "model_id" not in self.model_fields_set:
                self.model_id = models[0]
            elif self.model_id not in models:
                raise ValueError(
                    f"model_id {self.model_id!r} must be one of byoc.allowed_models "
                    "— it is the primary model (env MODEL_ID)"
                )
            elif models[0] != self.model_id:
                models.remove(self.model_id)
                models.insert(0, self.model_id)
        # Omitting the list still authorizes model_id, so it needs the same
        # literal-resource validation as explicit allowlist entries.
        byoc_model_target(self.model_id)
        return self

    @property
    def allowed_model_ids(self) -> list[str]:
        """Every model this agent's execution role may invoke; entry [0] is the
        primary (= ``model_id``). Only byoc can carry more than one — every other
        method (and every byoc spec without the list) reads back as [model_id]."""
        if self.byoc and self.byoc.allowed_models:
            return list(self.byoc.allowed_models)
        return [self.model_id]

    @model_validator(mode="after")
    def _tool_auth_placement(self) -> "AgentSpec":
        """Where an ``auth`` block may sit, and what a ``rest`` tool must carry.

        ``rest`` tools and ``auth`` blocks are honoured by zip_runtime (the strands
        template renders the identity client) and byoc (declaration only), so every
        other method refuses them instead of deploying an agent whose console
        shows auth its runtime never performs. Harness/container/studio agents get
        outbound auth through a Gateway target bound to a Connection instead.
        """
        carriers = [t for t in self.tools if t.auth is not None or t.type == "rest"]
        if not carriers:
            return self
        if self.method not in TOOL_AUTH_METHODS:
            raise ValueError(
                "rest tools / tool auth are supported by the zip_runtime and byoc "
                "methods only — attach a Gateway target bound to a Connection for "
                "the other methods"
            )
        if self.protocol != "http":
            raise ValueError(
                f"rest tools / tool auth are not supported by protocol={self.protocol} "
                "runtimes"
            )
        if self.code or self.code_bundle:
            raise ValueError(
                "rest tools / tool auth cannot be combined with code/code_bundle — "
                "those specs deploy their own source and never render the identity "
                "client"
            )
        names = [t.name for t in carriers]
        if len(names) != len(set(names)):
            raise ValueError("rest / auth tool names must be unique")
        for tool in self.tools:
            if tool.type == "rest" and not _REST_TOOL_NAME_RE.match(tool.name):
                raise ValueError(
                    f"rest tool name {tool.name!r} must match {_REST_TOOL_NAME_RE.pattern} "
                    "(it becomes the model-facing function name)"
                )
            if tool.type == "rest" and self.method != "byoc":
                url = str((tool.config or {}).get("url") or "")
                if not url.startswith(("http://", "https://")):
                    raise ValueError(
                        f"rest tool '{tool.name}' requires config.url (http/https)"
                    )
            if tool.auth is not None and tool.type not in ("rest", "mcp"):
                raise ValueError(
                    f"tool '{tool.name}': auth applies to rest and mcp tools only — "
                    "gateway tools are authenticated by the gateway's own targets"
                )
        return self

    @model_validator(mode="after")
    def _mcp_constraints(self) -> "AgentSpec":
        """An MCP server is a tool, not an agent.

        It is reached only through the Gateway, which presents a token of the
        server's own Cognito client — so its inbound auth is platform-owned JWT
        (stamped at deploy), and it carries no tools, memory or outbound-auth
        declarations of its own.
        """
        if self.protocol != "mcp":
            if self.mcp is not None:
                raise ValueError("mcp settings require protocol='mcp'")
            return self
        if self.method != "byoc":
            raise ValueError(
                "protocol='mcp' is supported by the byoc method only — upload the "
                "server as a code zip, a Dockerfile context or an ECR image"
            )
        if self.mcp is None:
            raise ValueError("protocol='mcp' requires the mcp settings block")
        if self.mcp.stdio_wrapper is not None and (
            self.byoc is None or self.byoc.artifact_kind != "code_zip"
        ):
            raise ValueError(
                "mcp.stdio_wrapper applies to artifact_kind=code_zip only — a Dockerfile "
                "context or image can run the bridge itself (samples/mcp_stdio_bridge)"
            )
        if self.tools:
            raise ValueError(
                "an MCP server declares no tools of its own — its tools are what it "
                "serves on /mcp"
            )
        if self.inbound_auth is not None and self.inbound_auth.mode != "jwt":
            raise ValueError(
                "an MCP server's inbound auth is the platform-managed JWT authorizer "
                "for its Gateway client — omit inbound_auth"
            )
        # never wired into an MCP server: it has no memory session of its own
        self.memory = MemoryConfig(short_term=False, long_term=False)
        return self

    @model_validator(mode="after")
    def _a2a_constraints(self) -> "AgentSpec":
        if self.protocol == "a2a" and self.method != "zip_runtime":
            raise ValueError(
                "the A2A protocol is only supported by the zip_runtime method in v1"
            )
        if self.protocol == "a2a" and (self.code or self.code_bundle):
            raise ValueError(
                "protocol=a2a always uses the platform A2A template — "
                "custom code/code_bundle is not supported in v1"
            )
        if self.a2a_skills and self.protocol != "a2a":
            raise ValueError("a2a_skills require protocol=a2a")
        if self.protocol == "a2a":
            ids = [s.id for s in self.a2a_skills]
            if len(ids) != len(set(ids)):
                raise ValueError("a2a_skills ids must be unique")
        return self

    @model_validator(mode="after")
    def _inference_knobs_supported(self) -> "AgentSpec":
        """Refuse a knob the target cannot honour instead of dropping it silently.

        ``max_tokens`` maps only onto the managed harness request. ``reasoning_effort``
        is an OpenAI-specific request field: sent to a Claude, Nova or other model it
        is either rejected by the provider or ignored, so it is accepted only for an
        OpenAI model on native Bedrock (Converse), the one pass-through shape the
        platform has verified. Bedrock Mantle (Responses API) is refused rather than
        guessed at.
        """
        if self.max_tokens is not None and self.method != "harness":
            raise ValueError("max_tokens is supported by the harness method only")
        if self.reasoning_effort is None:
            return self
        if self.method != "harness":
            raise ValueError("reasoning_effort is supported by the harness method only")
        if not is_openai_model_id(self.model_id):
            raise ValueError(
                f"reasoning_effort applies to OpenAI GPT-5.x / GPT-6 models only; "
                f"{self.model_id!r} is not an OpenAI model id"
            )
        if self.model_source != "bedrock":
            raise ValueError(
                "reasoning_effort is supported for OpenAI models on native Bedrock "
                "(model_source=bedrock, Converse) only — the Bedrock Mantle Responses "
                "pass-through shape is not verified, so it is refused rather than guessed"
            )
        return self

    @model_validator(mode="after")
    def _native_tools_supported(self) -> "AgentSpec":
        if self.native_tools and self.method != "harness":
            raise ValueError("native_tools is supported by the harness method only")
        if len(self.native_tools) != len(set(self.native_tools)):
            raise ValueError("native_tools must be unique")
        return self

    @model_validator(mode="after")
    def _allowed_tools_shape(self) -> "AgentSpec":
        for pattern in self.allowed_tools or []:
            if not 1 <= len(pattern) <= ALLOWED_TOOL_MAX_LEN:
                raise ValueError(
                    f"allowed_tools entry {pattern!r} must be 1–{ALLOWED_TOOL_MAX_LEN} characters"
                )
            if not _ALLOWED_TOOL_RE.match(pattern):
                raise ValueError(
                    f"allowed_tools entry {pattern!r} must match '*' or '@?name(/tool)?'"
                )
        return self

    @model_validator(mode="before")
    @classmethod
    def _studio_requirements(cls, data: Any) -> Any:
        """The Studio canvas stored a bare ``strands-agents[openai]`` and left its version
        to the platform's own strands-agents pin. Stored specs, snapshots and bundles
        carry it bare, or at the pin of the day it was written down. Wherever one is read
        it takes today's, so a later platform upgrade needs nothing from the agent."""
        if not isinstance(data, dict) or data.get("method") != "studio":
            return data
        entries = data.get("requirements")
        if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
            return data
        from app.templates.strands_agent import base_requirements  # imports this module

        platform = [*base_requirements(), STRANDS_TOOLS_REQUIREMENT]
        return {**data, "requirements": pin_to_platform(entries, platform)}

    @model_validator(mode="after")
    def _allowed_models_shape(self) -> "AgentSpec":
        if self.allowed_models is None:
            return self
        if self.method != "studio":
            raise ValueError(
                "allowed_models applies to existing studio agents only — byoc has its own "
                "byoc.allowed_models"
            )
        self.allowed_models = exact_model_ids(self.allowed_models)
        return self

    @model_validator(mode="after")
    def _requirements_are_pinned(self) -> "AgentSpec":
        # Refused here rather than mid-deploy so the console shows the problem
        # before a build starts. Only the caller-supplied list is checked; the
        # platform's own lists keep their ranges by design and the package
        # stage's hashed lockfile is what makes the resolved set reproducible.
        assert_all_pinned(self.requirements)
        return self

    @field_validator("network", mode="before")
    @classmethod
    def _one_network_shape(cls, value: Any) -> Any:
        # left_to_right would let {profile_id, subnets} fall through to VpcNetwork and
        # silently drop the profile; a spec names its network one way only
        if isinstance(value, dict) and "profile_id" in value and (
            "subnets" in value or "security_groups" in value
        ):
            raise ValueError(
                "network takes either {profile_id} or {subnets, security_groups}, not both"
            )
        return value

    @model_validator(mode="after")
    def _requirement_ranges_are_plain(self) -> "AgentSpec":
        # Compile input on a later rebuild, so it is held to the index-only boundary:
        # no URL, VCS reference, option, or newline that would add a second line.
        assert_plain_ranges(self.requirement_ranges)
        return self

    @model_validator(mode="after")
    def _byo_needs_vpc(self) -> "AgentSpec":
        # Despite the name this is the spec's whole mount-vs-method gate: it refuses the
        # session output folder / S3 bucket mounts on a method that cannot take them
        # (Harness), BYO mounts on a method outside BYO_MOUNT_METHODS, and NFS mounts
        # without a network profile that cannot be endpoint mounts.
        # An NFS mount (S3 Files / EFS) of an agent in a VPC is a VPC mount: the mount
        # targets are reached from the runtime's ENIs (design storage-mounts §3.2). On
        # PUBLIC it is an endpoint mount through the regional endpoint, which AgentCore
        # offers on platform V2 only (`endpoint_mount_refusal`). Refused, not dropped,
        # so a spec never shows a mount its runtime does not have.
        if self.filesystem.outputs is not None and self.method in BUCKET_MOUNT_UNSUPPORTED:
            raise ValueError(
                f"the session output folder is not supported by the {self.method} "
                f"method: {BUCKET_MOUNT_UNSUPPORTED[self.method]}"
            )
        if not self.filesystem.byo:
            return self
        if self.method not in BYO_MOUNT_METHODS:
            reason = BYO_MOUNT_UNSUPPORTED.get(self.method, "not probed yet")
            raise ValueError(
                f"BYO file systems (S3 Files / EFS) are not supported by the "
                f"{self.method} method ({reason}); it mounts session storage only"
            )
        for mount in self.filesystem.bucket_mounts():
            if self.method in BUCKET_MOUNT_UNSUPPORTED:
                raise ValueError(
                    f"S3 bucket mounts ('{mount.storage_id}') are not supported by the "
                    f"{self.method} method: {BUCKET_MOUNT_UNSUPPORTED[self.method]}"
                )
        if self.filesystem.needs_vpc and self.network is None:
            refusal = endpoint_mount_refusal(self.method, self.platform_version)
            if refusal is not None:
                raise ValueError(
                    f"S3 Files / EFS mounts without a network profile are endpoint mounts, "
                    f"and {refusal} — switch the agent to Runtime platform V2, or choose a "
                    "network profile (VPC mount)"
                )
        return self

    @property
    def platform_version(self) -> str | None:
        """The Runtime platform the spec asks for (`runtime_config`), None when unset."""
        return self.runtime_config.platform_version if self.runtime_config else None

    @property
    def endpoint_mounts(self) -> bool:
        """The spec's NFS mounts (S3 Files / EFS) are endpoint mounts: it has some, runs
        on PUBLIC, and its method and platform take them. False for VPC mounts."""
        return (self.filesystem.needs_vpc and self.network is None
                and endpoint_mount_refusal(self.method, self.platform_version) is None)

    @model_validator(mode="after")
    def _kb_method_supported(self) -> "AgentSpec":
        if self.knowledge_bases and self.method not in KB_METHODS:
            raise ValueError(
                "knowledge_bases are supported by the harness, zip_runtime and "
                "container methods; the Strands Studio canvas (studio) has no "
                "retrieval tool contract yet"
            )
        if self.knowledge_bases and self.protocol == "a2a":
            raise ValueError(
                "knowledge_bases are not supported by protocol=a2a runtimes "
                "(the A2A template carries no retrieval tool)"
            )
        return self

    @model_validator(mode="after")
    def _context_layer_supported(self) -> "AgentSpec":
        """Where a COA context layer can be wired: a Harness (per-request tools
        override) or an HTTP Strands runtime rendered from the template (an as_user
        MCP tool). Refused, not dropped, everywhere else."""
        if self.context_layer is None:
            return self
        unsupported = None
        if self.method not in context_layer_support.SUPPORTED_METHODS:
            unsupported = (
                f"the {self.method} method cannot attach a COA context layer — only "
                "harness and zip_runtime agents can"
            )
        elif self.protocol != "http":
            unsupported = "protocol=a2a runtimes cannot attach a COA context layer"
        elif self.code or self.code_bundle:
            unsupported = (
                "a context layer cannot be combined with code/code_bundle — those specs "
                "deploy their own source and never render the COA tool"
            )
        elif any(tool.name == context_layer_support.TOOL_NAME for tool in self.tools):
            unsupported = (
                f"tool name {context_layer_support.TOOL_NAME!r} is reserved for the COA "
                "context layer"
            )
        if unsupported:
            raise PydanticCustomError(
                "context_layer.unsupported_method", unsupported, {"method": self.method}
            )
        return self

    @model_validator(mode="after")
    def _agent_context_supported(self) -> "AgentSpec":
        """Where an Agent Context can be wired: a Harness (a SigV4 remote_mcp tool), an
        HTTP Strands runtime rendered from the template, or a Claude Agent SDK
        container (both render the MCP client). Refused, not dropped, everywhere else —
        and never next to a COA context layer: an agent has one source of business
        context."""
        if self.agent_context is None:
            return self
        unsupported = None
        if self.context_layer is not None:
            unsupported = (
                "an agent reads one source of business context: remove the COA context "
                "layer to bind an Agent Context"
            )
        elif self.method not in agent_context_support.SUPPORTED_METHODS:
            unsupported = (
                f"the {self.method} method cannot bind an Agent Context — only harness, "
                "zip_runtime and container agents can"
            )
        elif self.method == "zip_runtime" and self.protocol != "http":
            unsupported = "protocol=a2a runtimes cannot bind an Agent Context"
        elif self.code or self.code_bundle:
            unsupported = (
                "an Agent Context cannot be combined with code/code_bundle — those specs "
                "deploy their own source and never render the AWS Context tools"
            )
        elif any(tool.name == agent_context_support.SERVER_NAME for tool in self.tools):
            unsupported = (
                f"tool name {agent_context_support.SERVER_NAME!r} is reserved for the "
                "Agent Context"
            )
        if unsupported:
            raise PydanticCustomError(
                "agent_context.unsupported", unsupported, {"method": self.method}
            )
        return self

    @model_validator(mode="after")
    def _toolkits_supported(self) -> "AgentSpec":
        """Toolkits only exist where the Strands template actually renders.

        Rejected rather than silently dropped: a toolkit that quietly vanished
        would leave an agent whose console shows five tools and whose runtime has
        none, and whose readiness panel then waits forever for calls that can
        never happen.
        """
        if not self.toolkits:
            return self
        if self.method != "zip_runtime":
            raise ValueError(
                "toolkits are supported by the zip_runtime method only — the managed "
                "harness has no generated code to inline them into, and the Strands "
                "Studio canvas and Claude Agent SDK container generate their own"
            )
        if self.protocol != "http":
            raise ValueError(
                "toolkits are not supported by protocol=a2a runtimes "
                "(the A2A server uses its own template)"
            )
        if self.code or self.code_bundle:
            raise ValueError(
                "toolkits cannot be combined with code/code_bundle — those specs "
                "deploy their own source and never render the Strands template"
            )
        if len(self.toolkits) != len(set(self.toolkits)):
            raise ValueError("toolkits must be unique (a toolkit inlined twice "
                             "would redefine its functions)")
        return self

    @model_validator(mode="after")
    def _code_bundle_valid(self) -> "AgentSpec":
        if self.code_bundle is None:
            return self
        if self.code:
            raise ValueError("code and code_bundle are mutually exclusive")
        if "main.py" not in self.code_bundle:
            raise ValueError("code_bundle must contain main.py (the entrypoint)")
        if len(self.code_bundle) > 64:
            raise ValueError("code_bundle exceeds 64 files")
        total = 0
        for path, content in self.code_bundle.items():
            pure = PurePosixPath(path)
            if pure.is_absolute() or ".." in pure.parts or "\\" in path:
                raise ValueError(f"code_bundle path '{path}' is not a safe relative path")
            total += len(content.encode("utf-8"))
        if total > 1_000_000:
            raise ValueError("code_bundle exceeds 1MB of source")
        return self

    @model_validator(mode="after")
    def _tool_description_overrides_valid(self) -> "AgentSpec":
        for name, description in self.tool_description_overrides.items():
            if not name or len(name) > 200:
                raise ValueError("tool description override names must be 1-200 characters")
            if len(description) > 4000:
                raise ValueError(
                    f"tool description override for '{name}' exceeds 4000 characters"
                )
        return self


class InvokeRequest(AttachmentRequest):
    session_id: str | None = SessionIdField
    actor_id: str = "default"


class InvokeResponse(BaseModel):
    text: str
    session_id: str
    latency_ms: int
    # T35: "rule" when a curated answer short-circuited the model, "model" otherwise.
    # Must be on the console response as well as `/v1` — one invoke chain, one contract —
    # or a curated answer reads as the model's own.
    answered_by: str = "model"


def _clean_resource_ids(ids: list[str], label: str) -> list[str]:
    cleaned = list(dict.fromkeys(resource_id.strip() for resource_id in ids))
    if any(not resource_id for resource_id in cleaned):
        raise ValueError(f"{label} IDs cannot be empty")
    if len(cleaned) > 100:
        raise ValueError(f"cannot import more than 100 unique {label} IDs")
    if any(len(resource_id) > 256 for resource_id in cleaned):
        raise ValueError(f"{label} IDs cannot exceed 256 characters")
    return cleaned


class ConvertRequest(BaseModel):
    """Optional body of a Harness → Runtime conversion."""

    # the business project the twin is filed under (services/agent_project)
    project_id: str | None = Field(default=None, max_length=32)


class RuntimeImportRequest(BaseModel):
    """One import call carries both discovered resource kinds; either may be empty."""

    runtime_ids: list[str] = []
    harness_ids: list[str] = []
    # the business project new imports are filed under (services/agent_project)
    project_id: str | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def _unique_bounded_ids(self) -> "RuntimeImportRequest":
        self.runtime_ids = _clean_resource_ids(self.runtime_ids, "Runtime")
        self.harness_ids = _clean_resource_ids(self.harness_ids, "Harness")
        if not self.runtime_ids and not self.harness_ids:
            raise ValueError("provide at least one Runtime ID or Harness ID to import")
        return self
