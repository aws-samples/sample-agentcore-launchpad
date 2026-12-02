"""Typed HTTP contracts for Gateway and Policy governance."""

from datetime import datetime
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
POLICY_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_]{0,47}$"


class MutationEnvelope(BaseModel):
    expected_gateway_updated_at: datetime | None = None
    expected_policy_updated_at: datetime | None = None
    acknowledged_gateway_ids: list[str] = Field(default_factory=list, max_length=100)
    confirmation_name: str | None = Field(default=None, max_length=100)
    override_reason: str | None = Field(default=None, max_length=1000)

    @field_validator("acknowledged_gateway_ids")
    @classmethod
    def validate_acknowledged_ids(cls, value: list[str]) -> list[str]:
        for gateway_id in value:
            if not gateway_id or len(gateway_id) > 128:
                raise ValueError("invalid acknowledged Gateway ID")
        return sorted(set(value))


class EngineRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    name: str | None = Field(default=None, pattern=POLICY_NAME_PATTERN)
    mode: Literal["LOG_ONLY", "ENFORCE"] = "ENFORCE"
    authorization_model: Literal["allowlist", "preserve_traffic", "custom"] = "allowlist"
    high_risk_acknowledged: bool = False

    @model_validator(mode="after")
    def validate_preserve_traffic(self) -> "EngineRequest":
        if self.authorization_model == "preserve_traffic" and not self.high_risk_acknowledged:
            raise ValueError("preserve_traffic requires high-risk acknowledgement")
        return self


class PolicyCreateRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    name: str = Field(pattern=POLICY_NAME_PATTERN)
    statement: str = Field(min_length=1, max_length=50_000)
    description: str | None = Field(default=None, max_length=500)
    # `guardrail`: a guardrail policy authored from the Governance templates; the
    # statement is validated against the engine's guardrail checks before CreatePolicy
    authorization_model: Literal["allowlist", "preserve_traffic", "custom", "guardrail"] = (
        "allowlist"
    )
    high_risk_acknowledged: bool = False
    manual_actions: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_authorization_model(self) -> "PolicyCreateRequest":
        if self.authorization_model == "preserve_traffic" and not self.high_risk_acknowledged:
            raise ValueError("preserve_traffic requires high-risk acknowledgement")
        if any(not action.strip() or len(action) > 256 for action in self.manual_actions):
            raise ValueError("manual action identifiers must be non-empty and at most 256 chars")
        return self


class PolicyUpdateRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    expected_policy_updated_at: datetime
    statement: str = Field(min_length=1, max_length=50_000)
    description: str | None = Field(default=None, max_length=500)
    manual_actions: list[str] = Field(default_factory=list, max_length=100)


class PolicyDeleteRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    expected_policy_updated_at: datetime


class PolicyTransitionRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    expected_policy_updated_at: datetime
    evidence_range: Literal["1h", "6h", "24h", "7d"] = "24h"
    audit_id: str | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def validate_override(self) -> "PolicyTransitionRequest":
        if self.override_reason is not None and not self.override_reason.strip():
            raise ValueError("override_reason cannot be empty")
        return self


class GatewayModeRequest(PolicyTransitionRequest):
    expected_policy_updated_at: datetime | None = None
    mode: Literal["LOG_ONLY", "ENFORCE"]


class GenerationRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    text: str = Field(min_length=10, max_length=4000)
    name: str = Field(default="launchpad_generated", pattern=POLICY_NAME_PATTERN)


class RegistryImportRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    record_name: str | None = Field(default=None, min_length=1, max_length=100)
    apply_update: bool = False


class RetireLegacyRequest(MutationEnvelope):
    expected_gateway_updated_at: datetime
    record_ids: list[str] = Field(min_length=1, max_length=100)


class GatewayAction(BaseModel):
    name: str
    target_id: str
    target_name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    verified: bool
    source: Literal["control_schema", "live_tools_list", "manual"]


class OperationView(BaseModel):
    id: str
    gateway_id: str
    operation: str
    status: Literal["pending", "running", "succeeded", "failed", "partial", "interrupted"]
    error: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class RateConfigRequest(BaseModel):
    """One ``RateConfig`` — the semantic bounds are checked by the service so the
    console gets a ``detail.reason`` instead of a pydantic location list."""

    model_config = ConfigDict(extra="forbid")

    rate: float
    period: str


class RateLimitEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimensions: dict[str, str]
    requests: list[RateConfigRequest] | None = None
    tokens: list[RateConfigRequest] | None = None
    connections: list[RateConfigRequest] | None = None


class RateLimitCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    dimension_keys: list[str] = Field(
        validation_alias=AliasChoices("dimension_keys", "dimensionKeys"),
    )
    entries: list[RateLimitEntryRequest]
    description: str | None = None


class RateLimitUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    entries: list[RateLimitEntryRequest]
    description: str | None = None
    # Immutable on AWS. Accepted here only so the service can answer 422 with a
    # reason instead of letting an ignored field pass silently.
    dimension_keys: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("dimension_keys", "dimensionKeys"),
    )


# ---- Policy guardrails (third-party providers + guardrail policy authoring) ----

GUARDRAIL_PROVIDER_ID_PATTERN = r"^(CheckPoint|Netskope|PromptSecurity|Rubrik|Zscaler)$"
GUARDRAIL_EFFECT = Literal["suppressOutput", "interruptOutput", "redactOutput", "redactInput"]
API_KEY_PROVIDER_ARN_PATTERN = (
    r"^arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:[0-9]{12}:token-vault/[A-Za-z0-9_-]+"
    r"/apikeycredentialprovider/[A-Za-z0-9_-]{1,128}$"
)


class GuardrailProviderRequest(MutationEnvelope):
    """Register or change one third-party guardrail provider on the attached engine.

    ``api_key`` is write-only: it is stored in AgentCore Identity and never echoed,
    journaled or logged. ``credential_provider_arn`` reuses an existing AgentCore
    Identity API key credential provider instead.
    """

    api_key: SecretStr | None = None
    credential_provider_arn: str | None = Field(
        default=None, max_length=2048, pattern=API_KEY_PROVIDER_ARN_PATTERN
    )
    url: str | None = Field(default=None, min_length=9, max_length=2048)
    reset_url: bool = False
    expected_engine_updated_at: datetime | None = None

    @model_validator(mode="after")
    def validate_credentials(self) -> "GuardrailProviderRequest":
        key = self.api_key.get_secret_value() if self.api_key is not None else None
        if key is not None and not (1 <= len(key.strip()) <= 4096):
            raise ValueError("api_key must be 1-4096 characters")
        if key is not None and self.credential_provider_arn:
            raise ValueError("give either api_key or credential_provider_arn, not both")
        if self.url and self.reset_url:
            raise ValueError("give either url or reset_url, not both")
        return self


class GuardrailProviderDeleteRequest(MutationEnvelope):
    expected_engine_updated_at: datetime | None = None


class GuardrailValidateRequest(BaseModel):
    statement: str = Field(min_length=1, max_length=50_000)
    # the policy being edited, excluded from the combination checks
    policy_id: str | None = Field(default=None, pattern=IDENTIFIER_PATTERN)


class GuardrailDraftRequest(BaseModel):
    effect: GUARDRAIL_EFFECT
    action: str = Field(min_length=1, max_length=256)
    check: str = Field(
        min_length=3, max_length=256, pattern=r"^[A-Z][A-Za-z0-9_]*(::[A-Z][A-Za-z0-9_]*)+$"
    )
    categories: list[str] = Field(default_factory=list, max_length=50)
    paths: list[str] = Field(min_length=1, max_length=10)
    threshold: str = Field(default="0.5", pattern=r"^(0(\.[0-9]{1,4})?|1(\.0{1,4})?)$")
    level: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    profile: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("categories")
    @classmethod
    def validate_categories(cls, value: list[str]) -> list[str]:
        for category in value:
            if not category or len(category) > 64 or not category.replace("_", "").isalnum():
                raise ValueError("categories are upper-case identifiers")
        return list(dict.fromkeys(value))

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, value: list[str]) -> list[str]:
        cleaned = [path.strip() for path in value]
        for path in cleaned:
            if not path or len(path) > 512 or '"' in path or "\n" in path:
                raise ValueError("each data path is a single-line JSONPath or context path")
            if not (path.startswith("$") or path.startswith("context.")):
                raise ValueError("a data path starts with `$` or `context.`")
        return cleaned

    @field_validator("profile")
    @classmethod
    def validate_profile(cls, value: str | None) -> str | None:
        if value is not None and ('"' in value or "\\" in value or "\n" in value):
            raise ValueError("profile must not contain quotes, backslashes or newlines")
        return value
