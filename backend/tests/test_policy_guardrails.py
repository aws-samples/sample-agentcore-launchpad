"""Policy guardrails: statement parsing, local validation, templates, providers.

Shapes are lifted from the live service (2026-12-02, an isolated spike gateway in
the dev account): ``fixtures/policy_provider_capabilities.json`` is a real
GetPolicyEngine ``policyInformationProviderConfiguration`` with all five
third-party providers registered (account id and key ARN sanitized), and the error
strings asserted below are the ones CreatePolicy / UpdatePolicyEngine returned.
"""

import copy
import json
from pathlib import Path

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import PolicyChange
from app.schemas.governance import (
    GuardrailDraftRequest,
    GuardrailProviderDeleteRequest,
    GuardrailProviderRequest,
    PolicyCreateRequest,
    PolicyUpdateRequest,
)
from app.services import governance, policy_guardrails
from app.services.agentcore import policy as policy_api

from .conftest import ws_ctx
from .test_governance_policy_lifecycle import FakeControl, FakeIam

FIXTURE = Path(__file__).parent / "fixtures" / "policy_provider_capabilities.json"
ALL_PROVIDERS = json.loads(FIXTURE.read_text())
GW_ARN = "arn:aws:bedrock-agentcore:us-west-2:123:gateway/gw-1"
OUT = '["$.result.content[*].text"]'
# `when guardrails { … }` tails reused across cases
WHEN_EMAIL = (
    f' when guardrails {{ BedrockGuardrails::SensitiveInformation(["EMAIL"], {OUT}).count() > 0 }};'
)
WHEN_ZSCALER_PII = f' when guardrails {{ Zscaler::PII(["EMAIL_ADDRESS"], {OUT}).count() > 0 }};'
WHEN_HATE = (
    f' when guardrails {{ BedrockGuardrails::ContentFilter(["HATE"], {OUT})'
    '.maxConfidenceScore().greaterThan(decimal("0.5")) };'
)


def _head(effect: str, action: str = "crm___lookup_customer", gateway: str = GW_ARN) -> str:
    return (
        f'{effect}(principal, action == AgentCore::Action::"{action}", '
        f'resource == AgentCore::Gateway::"{gateway}")'
    )


def _builtin_only() -> dict:
    return {"BedrockGuardrails": copy.deepcopy(ALL_PROVIDERS["BedrockGuardrails"])}


def _engine(providers: dict | None = None, status: str = "ACTIVE", reasons=None) -> dict:
    return {
        "policyEngineId": "pe-1",
        "policyEngineArn": "arn:aws:bedrock-agentcore:us-west-2:123:policy-engine/pe-1",
        "name": "pe",
        "status": status,
        "statusReasons": reasons or [],
        "policyInformationProviderConfiguration": providers or _builtin_only(),
    }


MCP_TARGET = {
    "targetId": "T000000001",
    "name": "crm",
    "targetConfiguration": {
        "mcp": {
            "lambda": {
                "lambdaArn": "arn:aws:lambda:us-west-2:123:function:crm",
                "toolSchema": {
                    "inlinePayload": [
                        {
                            "name": "lookup_customer",
                            "description": "Look a customer up",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "note": {"type": "string"},
                                    "limit": {"type": "integer"},
                                },
                            },
                        }
                    ]
                },
            }
        }
    },
}
HTTP_TARGET = {
    "targetId": "T000000002",
    "name": "runtime",
    "targetConfiguration": {"http": {"agentcoreRuntime": {"arn": "arn:runtime"}}},
}
INFERENCE_TARGET = {
    "targetId": "T000000003",
    "name": "ClaimsChat",
    "targetConfiguration": {"inference": {"connector": {"type": "bedrock-mantle"}}},
}
GATEWAY = {"gatewayId": "gw-1", "gatewayArn": GW_ARN, "name": "payments-gw"}


def _validate(statement: str, *, engine=None, targets=None, policies=None, exclude=None):
    return policy_guardrails.validate_statement(
        statement,
        gateway=GATEWAY,
        engine=engine if engine is not None else _engine(),
        targets=targets if targets is not None else [MCP_TARGET, HTTP_TARGET, INFERENCE_TARGET],
        policies=policies,
        exclude_policy_id=exclude,
    )


def _codes(result: dict, key: str = "errors") -> list[str]:
    return [issue["code"] for issue in result[key]]


# ---------------------------------------------------------------------------
# parsing + definition member
# ---------------------------------------------------------------------------


def test_parse_reads_effect_actions_gateway_and_checks():
    statement = (
        "// mask emails\n@id(\"mask\")\n"
        + _head("redactOutput")
        + ' when guardrails { BedrockGuardrails::SensitiveInformation(["EMAIL", "PHONE"], '
        '["$.result.content[*].text", "$.result.structuredContent.note"]).count() > 0 };'
    )
    parsed = policy_guardrails.parse_statement(statement)
    assert parsed.effect == "redactOutput"
    assert parsed.actions == ["crm___lookup_customer"]
    assert parsed.gateway_arns == [GW_ARN]
    assert parsed.guardrails_block and parsed.guardrail
    [check] = parsed.checks
    assert check.name == "BedrockGuardrails::SensitiveInformation"
    assert check.categories == ["EMAIL", "PHONE"]
    assert check.paths == ["$.result.content[*].text", "$.result.structuredContent.note"]


def test_parse_profile_and_single_argument_checks():
    parsed = policy_guardrails.parse_statement(
        _head("interruptOutput")
        + ' when guardrails { !Zscaler::Custom("finance-team", [context.output.note]).allowed()'
        ' || Zscaler::PromptInjection(["$.result.content[*].text"]).confidenceScore'
        '.greaterThan(decimal("0.7")) };'
    )
    custom, injection = parsed.checks
    assert (custom.profile, custom.paths) == ("finance-team", ["context.output.note"])
    assert injection.categories is None and injection.paths == ["$.result.content[*].text"]


def test_plain_cedar_is_not_a_guardrail_and_keeps_the_cedar_member():
    cedar = (
        'permit(principal is AgentCore::OAuthUser, action == AgentCore::Action::"crm___x", '
        f'resource == AgentCore::Gateway::"{GW_ARN}") when {{ context.input.amount < 100 }};'
    )
    assert not policy_api.is_guardrail_statement(cedar)
    assert not policy_guardrails.parse_statement(cedar).guardrail
    assert policy_api.policy_definition(cedar) == {"cedar": {"statement": cedar}}
    assert policy_api.validation_mode(guardrail=False) == "FAIL_ON_ANY_FINDINGS"


def test_guardrail_statements_use_the_policy_member_and_ignore_findings():
    """Measured live: the `cedar` member answers `unexpected token guardrails`."""
    statement = _head("suppressOutput") + WHEN_HATE
    assert policy_api.is_guardrail_statement(statement)
    assert policy_api.policy_definition(statement) == {"policy": {"statement": statement}}
    temporal = 'forbid(principal, action, resource) when temporal { true };'
    assert policy_api.policy_definition(temporal) == {"policy": {"statement": temporal}}


def test_create_and_update_wrappers_pick_member_and_mode():
    calls = []

    class Client:
        def create_policy(self, **kwargs):
            calls.append(kwargs)
            return {"policyId": "p"}

        def update_policy(self, **kwargs):
            calls.append(kwargs)
            return {}

    guard = _head("redactInput") + (
        ' when guardrails { BedrockGuardrails::SensitiveInformation(["EMAIL"], ["$.note"])'
        ".count() > 0 };"
    )
    policy_api.create_policy(Client(), engine_id="pe", name="n", statement=guard)
    policy_api.update_policy(Client(), engine_id="pe", policy_id="p", statement=guard)
    policy_api.update_policy(Client(), engine_id="pe", policy_id="p", enforcement_mode="ACTIVE",
                             guardrail=True)
    policy_api.update_policy(Client(), engine_id="pe", policy_id="p", enforcement_mode="ACTIVE")
    ignore = "IGNORE_ALL_FINDINGS"
    assert "policy" in calls[0]["definition"] and calls[0]["validationMode"] == ignore
    assert "policy" in calls[1]["definition"] and calls[1]["validationMode"] == ignore
    assert calls[2]["validationMode"] == "IGNORE_ALL_FINDINGS" and "definition" not in calls[2]
    assert calls[3]["validationMode"] == "FAIL_ON_ANY_FINDINGS"


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------


def test_check_catalog_classifies_every_live_capability():
    catalog = policy_guardrails.check_catalog(_engine(copy.deepcopy(ALL_PROVIDERS)))
    assert catalog["BedrockGuardrails::SensitiveInformation"]["result"] == "methods"
    assert "EMAIL" in catalog["BedrockGuardrails::SensitiveInformation"]["categories"]
    assert catalog["BedrockGuardrails::SensitiveInformation"]["redact"] is True
    assert catalog["BedrockGuardrails::ContentFilter"]["redact"] is False
    assert catalog["Zscaler::Custom"]["result"] == "profile"
    assert catalog["Zscaler::PromptInjection"]["result"] == "score"
    assert catalog["Zscaler::PromptInjection"]["categorized"] is False
    assert catalog["CheckPoint::PromptAttack"]["result"] == "level"
    assert catalog["CheckPoint::PromptAttack"]["levels"][0] == "l1_confident"
    assert catalog["Netskope::InappropriateContent"]["methods"] == ["categories"]
    redactable = {name for name, cap in catalog.items() if cap["redact"]}
    assert redactable == set(policy_guardrails.REDACT_CHECKS)


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def test_valid_redact_output_on_an_mcp_tool():
    result = _validate(
        _head("redactOutput")
        + WHEN_EMAIL
    )
    assert result["guardrail"] and result["valid"], result
    assert result["validation_mode"] == "IGNORE_ALL_FINDINGS"
    assert result["warnings"] == []


def test_redact_needs_a_check_that_reports_locations():
    """Live: `redactOutput is not supported for the guardrails capability
    'BedrockGuardrails::ContentFilter' mentioned in the policy.`"""
    result = _validate(
        _head("redactOutput")
        + f' when guardrails {{ BedrockGuardrails::ContentFilter(["INSULTS"], {OUT})'
        '.maxConfidenceScore().greaterThan(decimal("0.5")) };'
    )
    assert "guardrail.redact_unsupported_check" in _codes(result)
    assert not result["valid"]


def test_output_effects_must_name_actions_and_this_gateway():
    """Live: `A interruptOutput policy must specify the actions it applies to …`."""
    no_action = (
        f'interruptOutput(principal, action, resource == AgentCore::Gateway::"{GW_ARN}") '
        + WHEN_EMAIL.lstrip()
    )
    assert "guardrail.actions_required" in _codes(_validate(no_action))
    other_gw = "arn:aws:bedrock-agentcore:us-west-2:123:gateway/other"
    other = _head("interruptOutput", gateway=other_gw) + (
        WHEN_EMAIL
    )
    assert "guardrail.gateway_mismatch" in _codes(_validate(other))
    no_gateway = (
        'suppressOutput(principal, action == AgentCore::Action::"crm___lookup_customer", resource) '
        + WHEN_EMAIL.lstrip()
    )
    assert "guardrail.gateway_required" in _codes(_validate(no_gateway))


def test_unregistered_provider_unknown_check_and_category():
    """Live: `Zscaler is not configured on this policy engine …` and `Invalid category
    'EMAILZ' for guardrail 'BedrockGuardrails::SensitiveInformation'`."""
    result = _validate(
        _head("interruptOutput")
        + WHEN_ZSCALER_PII
    )
    assert _codes(result) == ["guardrail.provider_not_registered"]
    result = _validate(
        _head("redactOutput")
        + WHEN_EMAIL.replace('"EMAIL"', '"EMAILZ"')
    )
    assert _codes(result) == ["guardrail.unknown_category"]
    result = _validate(
        _head("interruptOutput")
        + f" when guardrails {{ BedrockGuardrails::Toxicity({OUT})"
        '.confidenceScore.greaterThan(decimal("0.5")) };'
    )
    assert _codes(result) == ["guardrail.unknown_check"]


def test_streaming_effects_refuse_http_targets():
    """Live: `Gateway target 'my-runtime-target' is an HTTP target; a redactOutput policy
    applies only to the actions of inference and MCP targets.` (CREATE_FAILED)."""
    statement = _head("interruptOutput", "runtime___POST:/invocations") + (
        ' when guardrails { BedrockGuardrails::ContentFilter(["HATE"], ["$.output"])'
        '.maxConfidenceScore().greaterThan(decimal("0.5")) };'
    )
    assert "guardrail.http_target" in _codes(_validate(statement))
    suppress = statement.replace("interruptOutput", "suppressOutput", 1)
    assert "guardrail.http_target" not in _codes(_validate(suppress))


def test_condition_must_be_guardrail_checks_only():
    statement = (
        _head("suppressOutput")
        + WHEN_EMAIL.rstrip(";")
        + ' unless { principal.id == "admin" };'
    )
    assert "guardrail.condition_not_guardrail" in _codes(_validate(statement))


def test_documented_traps_are_warnings():
    redact_in = _head("redactInput", "ClaimsChat___POST:/v1/chat/completions") + (
        ' when guardrails { BedrockGuardrails::SensitiveInformation(["EMAIL"], '
        '["$.messages[*].content"]).count() > 0 };'
    )
    result = _validate(redact_in)
    assert result["valid"] and _codes(result, "warnings") == ["guardrail.redact_input_multi_value"]

    redact_out = _head("redactOutput") + (
        WHEN_EMAIL
    )
    suppress = {
        "id": "p-9",
        "name": "hold_all",
        "statement": _head("suppressOutput")
        + WHEN_HATE,
    }
    result = _validate(redact_out, policies=[suppress])
    assert _codes(result, "warnings") == ["guardrail.redact_with_suppress"]
    assert _codes(_validate(redact_out, policies=[suppress], exclude="p-9"), "warnings") == []

    wrong_path = _head("redactOutput") + (
        ' when guardrails { BedrockGuardrails::SensitiveInformation(["EMAIL"], '
        '["$.choices[*].message.content"]).count() > 0 };'
    )
    assert _codes(_validate(wrong_path), "warnings") == ["guardrail.output_path_unusual"]


def test_failed_provider_registration_is_a_warning():
    providers = copy.deepcopy(ALL_PROVIDERS)
    reason = "Zscaler: Invalid credentials for provider Zscaler (HTTP 401)"
    engine = _engine(providers, "UPDATE_FAILED", [reason])
    result = _validate(
        _head("redactOutput")
        + WHEN_ZSCALER_PII,
        engine=engine,
    )
    assert result["valid"]
    assert _codes(result, "warnings") == ["guardrail.provider_failed"]


def test_assert_valid_raises_a_422_with_the_issues():
    result = _validate(
        _head("redactOutput")
        + f' when guardrails {{ BedrockGuardrails::ContentFilter(["HATE"], {OUT}).count() > 0 }};'
    )
    with pytest.raises(AppError) as raised:
        policy_guardrails.assert_valid(result)
    assert raised.value.code == "governance.guardrail_invalid"
    assert raised.value.status_code == 422
    assert raised.value.detail["errors"][0]["code"] == "guardrail.redact_unsupported_check"


# ---------------------------------------------------------------------------
# templates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("effect", "check", "categories", "expected"),
    [
        ("redactOutput", "BedrockGuardrails::SensitiveInformation", ["EMAIL"], ".count() > 0"),
        ("interruptOutput", "BedrockGuardrails::ContentFilter", ["INSULTS", "MISCONDUCT"],
         '.maxConfidenceScore().greaterThan(decimal("0.6"))'),
        ("interruptOutput", "Netskope::InappropriateContent", ["CRIMES"],
         '.categories().containsAny(["CRIMES"])'),
        ("redactInput", "Zscaler::PII", ["EMAIL_ADDRESS"], ".count() > 0"),
        ("interruptOutput", "CheckPoint::PII", ["EMAIL"], ".count() > 0"),
        ("suppressOutput", "Zscaler::Toxicity", [], '.confidenceScore.greaterThan(decimal("0.6"))'),
        ("interruptOutput", "CheckPoint::PromptAttack", [], '.level == "l1_confident"'),
    ],
)
def test_templates_render_a_statement_that_validates(effect, check, categories, expected):
    engine = _engine(copy.deepcopy(ALL_PROVIDERS))
    capability = policy_guardrails.check_catalog(engine)[check]
    path = ["$.note"] if effect == "redactInput" else ["$.result.content[*].text"]
    condition = policy_guardrails.render_condition(
        check, capability, effect=effect, categories=categories, paths=path, threshold="0.6"
    )
    assert condition.endswith(expected)
    statement = policy_guardrails.render_statement(
        effect=effect, action="crm___lookup_customer", gateway_arn=GW_ARN, condition=condition
    )
    result = _validate(statement, engine=engine)
    assert result["valid"], result["errors"]
    assert policy_guardrails.parse_statement(statement).checks[0].name == check


def test_profile_template_needs_a_profile():
    catalog = policy_guardrails.check_catalog(_engine(copy.deepcopy(ALL_PROVIDERS)))
    capability = catalog["Zscaler::Custom"]
    with pytest.raises(AppError) as raised:
        policy_guardrails.render_condition(
            "Zscaler::Custom", capability, effect="interruptOutput", categories=[], paths=["$.x"]
        )
    assert raised.value.code == "governance.guardrail_profile_required"
    condition = policy_guardrails.render_condition(
        "Zscaler::Custom", capability, effect="interruptOutput", categories=[], paths=["$.x"],
        profile="finance",
    )
    assert condition == '!Zscaler::Custom("finance", ["$.x"]).allowed()'


def test_suggested_paths_and_effects_per_target_kind():
    discovered = governance.discover_actions([MCP_TARGET])
    rows = {row["name"]: row for row in policy_guardrails.guardrail_actions(
        [MCP_TARGET, HTTP_TARGET, INFERENCE_TARGET], discovered
    )}
    mcp = rows["crm___lookup_customer"]
    assert mcp["effects"] == list(policy_guardrails.GUARDRAIL_EFFECTS)
    assert mcp["paths"]["redactOutput"] == ["$.result.content[*].text"]
    assert mcp["paths"]["redactInput"] == ["$.note"]  # string inputs only
    chat = rows["ClaimsChat___POST:/v1/chat/completions"]
    assert chat["inferred"] and chat["paths"]["interruptOutput"] == ["$.choices[*].message.content"]
    assert chat["paths"]["redactInput"] == ["$.messages[-1].content"]
    assert policy_guardrails.effects_for_protocol("http") == ["suppressOutput"]


# ---------------------------------------------------------------------------
# provider URL rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "url", "ok"),
    [
        ("Zscaler", "https://api.zseclipse.net", True),
        ("Zscaler", "https://api.us1.zseclipse.net", True),
        ("Zscaler", "https://evil.example.com", False),
        ("Zscaler", "https://api.zseclipse.net:8443", False),
        ("CheckPoint", "https://api.lakera.ai", True),
        ("CheckPoint", "http://api.lakera.ai", False),
        ("Netskope", "https://acme.goskope.com/api/v2", True),
        ("Netskope", "https://acme.example.com/api/v2", False),
        ("PromptSecurity", "https://eu.prompt.security", True),
        ("Rubrik", "https://user:pw@webhooks.air-prod.predibase.com/x", False),
    ],
)
def test_provider_url_rules(provider, url, ok):
    if ok:
        policy_guardrails.validate_provider_url(provider, url)
    else:
        with pytest.raises(AppError) as raised:
            policy_guardrails.validate_provider_url(provider, url)
        assert raised.value.code == "governance.guardrail_provider_url_invalid"


# ---------------------------------------------------------------------------
# provider mutations (fake control plane)
# ---------------------------------------------------------------------------


class GuardrailControl(FakeControl):
    """FakeControl plus an attached engine with providers and AgentCore Identity."""

    def __init__(self, *, reject_keys: set[str] | None = None):
        super().__init__()
        self.engines["pe-1"] = {
            **_engine(),
            "createdAt": self._tick(),
            "updatedAt": self._tick(),
        }
        self.gateway["policyEngineConfiguration"] = {
            "arn": self.engines["pe-1"]["policyEngineArn"],
            "mode": "ENFORCE",
        }
        self.key_providers: dict[str, str] = {}
        self.deleted_keys: list[str] = []
        self.engine_updates: list[dict] = []
        self.reject_keys = reject_keys or set()
        self.targets = [MCP_TARGET]

    def list_gateway_targets(self, **_):
        return {"items": [{"targetId": t["targetId"], "name": t["name"]} for t in self.targets]}

    def get_gateway_target(self, *, targetId, **_):
        return next(t for t in self.targets if t["targetId"] == targetId)

    def get_api_key_credential_provider(self, *, name):
        if name not in self.key_providers:
            raise KeyError(name)
        return {"name": name, "credentialProviderArn": self._key_arn(name)}

    def create_api_key_credential_provider(self, *, name, apiKey, **_):
        self.key_providers[name] = apiKey
        return {"credentialProviderArn": self._key_arn(name)}

    def update_api_key_credential_provider(self, *, name, apiKey):
        self.key_providers[name] = apiKey

    def delete_api_key_credential_provider(self, *, name):
        self.key_providers.pop(name)
        self.deleted_keys.append(name)

    @staticmethod
    def _key_arn(name: str) -> str:
        return (
            "arn:aws:bedrock-agentcore:us-west-2:123:token-vault/default"
            f"/apikeycredentialprovider/{name}"
        )

    def update_policy_engine(self, *, policyEngineId, policyInformationProviderConfiguration):
        self.engine_updates.append(copy.deepcopy(policyInformationProviderConfiguration))
        engine = self.engines[policyEngineId]
        providers = engine["policyInformationProviderConfiguration"]
        reasons = []
        for provider_id, entry in policyInformationProviderConfiguration.items():
            if not entry:
                providers.pop(provider_id, None)
                continue
            config = entry["providerConfiguration"]
            current = copy.deepcopy(providers.get(provider_id) or ALL_PROVIDERS[provider_id])
            if "credentialProvider" in config:
                current["credentialProvider"] = config["credentialProvider"]
            if "url" in config:
                default_url = ALL_PROVIDERS[provider_id]["url"]
                current["url"] = config["url"].get("optionalValue") or default_url
            providers[provider_id] = current
            arn = current["credentialProvider"]["apiKey"]["arn"]
            if self.key_providers.get(arn.rsplit("/", 1)[-1]) in self.reject_keys:
                reasons.append(
                    f"{provider_id}: Invalid credentials for provider {provider_id} (HTTP 401)"
                )
        engine["status"] = "UPDATE_FAILED" if reasons else "ACTIVE"
        engine["statusReasons"] = reasons
        engine["updatedAt"] = self._tick()
        return {"status": "UPDATING"}


def _put(control, provider="Zscaler", **fields):
    db = SessionLocal()
    try:
        request = GuardrailProviderRequest(**fields)
        return policy_guardrails.put_provider(db, control, "default", "gw-1", provider, request)
    finally:
        db.close()


def test_register_provider_stores_the_key_in_identity_and_never_journals_it():
    control = GuardrailControl()
    result = _put(control, api_key="sk-live-secret")
    assert result["registered"] is True
    assert result["provider"]["id"] == "Zscaler"
    assert result["provider"]["credential"]["launchpad_managed"] is True
    [name] = control.key_providers
    assert name.startswith("lp-guardrail-zscaler-pe-1-")
    assert control.key_providers[name] == "sk-live-secret"
    update = control.engine_updates[0]["Zscaler"]["providerConfiguration"]
    assert update["credentialProvider"]["apiKey"]["arn"].endswith(name)
    assert "url" not in update  # the default URL
    db = SessionLocal()
    try:
        row = db.query(PolicyChange).filter_by(operation="guardrail_provider.put").one()
        assert row.status == "succeeded"
        assert "sk-live-secret" not in json.dumps([row.before, row.requested, row.after])
        assert row.requested["credential"] == "new_api_key"
    finally:
        db.close()


def test_a_rejected_new_provider_is_removed_again_and_its_key_deleted():
    """Live: a bad key leaves the engine UPDATE_FAILED ('Zscaler: Invalid credentials
    for provider Zscaler (HTTP 401)'), which blocks every other policy change."""
    control = GuardrailControl(reject_keys={"bad-key"})
    result = _put(control, api_key="bad-key")
    assert result["registered"] is False and result["restored"] is True
    assert result["failure_reasons"] == [
        "Zscaler: Invalid credentials for provider Zscaler (HTTP 401)"
    ]
    assert control.engines["pe-1"]["status"] == "ACTIVE"
    assert "Zscaler" not in control.engines["pe-1"]["policyInformationProviderConfiguration"]
    assert control.key_providers == {}
    db = SessionLocal()
    try:
        row = db.query(PolicyChange).filter_by(operation="guardrail_provider.put").one()
        assert row.status == "failed" and "HTTP 401" in row.error
    finally:
        db.close()


def test_a_rejected_rotation_goes_back_to_the_working_key():
    control = GuardrailControl(reject_keys={"bad-key"})
    first = _put(control, api_key="good-key")
    good_arn = first["provider"]["credential"]["arn"]
    second = _put(control, api_key="bad-key")
    assert second["registered"] is False and second["restored"] is True
    provider = control.engines["pe-1"]["policyInformationProviderConfiguration"]["Zscaler"]
    assert provider["credentialProvider"]["apiKey"]["arn"] == good_arn
    assert list(control.key_providers.values()) == ["good-key"]


def test_a_successful_rotation_deletes_the_superseded_launchpad_key():
    control = GuardrailControl()
    first = _put(control, api_key="key-1")
    _put(control, api_key="key-2")
    assert list(control.key_providers.values()) == ["key-2"]
    assert control.deleted_keys == [first["provider"]["credential"]["name"]]


def test_provider_registration_rules():
    control = GuardrailControl()
    with pytest.raises(AppError) as raised:
        _put(control, provider="Netskope", api_key="k")
    assert raised.value.code == "governance.guardrail_provider_url_required"
    with pytest.raises(AppError) as raised:
        _put(control, provider="Zscaler")
    assert raised.value.code == "governance.guardrail_provider_key_required"
    with pytest.raises(AppError) as raised:
        _put(control, provider="Zscaler", api_key="k", url="https://evil.example.com")
    assert raised.value.code == "governance.guardrail_provider_url_invalid"
    assert control.key_providers == {}  # nothing was stored for a refused request
    with pytest.raises(AppError) as raised:
        _put(control, provider="BedrockGuardrails", api_key="k")
    assert raised.value.code == "governance.guardrail_provider_builtin"
    result = _put(control, provider="Netskope", api_key="k", url="https://acme.goskope.com/api/v2")
    assert result["registered"] is True
    update = control.engine_updates[-1]["Netskope"]["providerConfiguration"]
    assert update["url"] == {"optionalValue": "https://acme.goskope.com/api/v2"}


def test_an_existing_credential_provider_can_be_reused():
    control = GuardrailControl()
    arn = (
        "arn:aws:bedrock-agentcore:us-west-2:111122223333:token-vault/default"
        "/apikeycredentialprovider/my-key"
    )
    result = _put(control, credential_provider_arn=arn)
    assert result["registered"] and result["provider"]["credential"] == {
        "type": "api_key", "arn": arn, "name": "my-key", "launchpad_managed": False,
    }
    assert control.key_providers == {}


def test_remove_provider_refuses_while_a_policy_calls_it():
    control = GuardrailControl()
    _put(control, api_key="k")
    control.policies["p-1"] = {
        "policyId": "p-1",
        "policyEngineId": "pe-1",
        "name": "mask_pii",
        "definition": {"policy": {"statement": _head("redactOutput") + WHEN_ZSCALER_PII}},
        "enforcementMode": "ACTIVE",
        "status": "ACTIVE",
    }
    db = SessionLocal()
    try:
        with pytest.raises(AppError) as raised:
            policy_guardrails.delete_provider(
                db, control, "default", "gw-1", "Zscaler", GuardrailProviderDeleteRequest()
            )
        assert raised.value.code == "governance.guardrail_provider_in_use"
        assert raised.value.detail == {"policies": ["mask_pii"]}
        control.policies.clear()
        result = policy_guardrails.delete_provider(
            db, control, "default", "gw-1", "Zscaler", GuardrailProviderDeleteRequest()
        )
    finally:
        db.close()
    assert result["removed"] is True
    assert control.engine_updates[-1] == {"Zscaler": {}}
    assert control.key_providers == {}  # the Launchpad-owned key went with it


def test_catalog_lists_providers_checks_actions_and_iam():
    control = GuardrailControl()
    catalog = policy_guardrails.guardrail_catalog(control, FakeIam(), "gw-1")
    assert [p["id"] for p in catalog["providers"]] == ["BedrockGuardrails"]
    assert catalog["providers"][0]["credential"]["type"] == "iam"
    assert {p["id"] for p in catalog["available_providers"]} == set(
        policy_guardrails.THIRD_PARTY_PROVIDERS
    )
    assert {c["name"] for c in catalog["checks"]} == {
        "BedrockGuardrails::ContentFilter",
        "BedrockGuardrails::PromptAttack",
        "BedrockGuardrails::SensitiveInformation",
    }
    assert [a["name"] for a in catalog["actions"]] == ["crm___lookup_customer"]
    assert catalog["iam"]["status"] == "pass"
    assert catalog["iam"]["missing_actions"] == []


# ---------------------------------------------------------------------------
# policy create / update path
# ---------------------------------------------------------------------------


def test_policy_create_refuses_an_invalid_guardrail_before_queueing():
    control = GuardrailControl()
    db = SessionLocal()
    try:
        request = PolicyCreateRequest(
            expected_gateway_updated_at=control.gateway["updatedAt"],
            name="mask",
            authorization_model="guardrail",
            statement=_head("redactOutput")
            + WHEN_HATE.replace(
                '.maxConfidenceScore().greaterThan(decimal("0.5"))', ".count() > 0"
            ),
        )
        with pytest.raises(AppError) as raised:
            governance.queue_policy_create(db, control, ws_ctx(), "gw-1", request)
        assert raised.value.code == "governance.guardrail_invalid"
        assert db.query(PolicyChange).count() == 0
        cedar = PolicyCreateRequest(
            expected_gateway_updated_at=control.gateway["updatedAt"],
            name="plain",
            authorization_model="guardrail",
            statement='permit(principal, action, resource);',
        )
        with pytest.raises(AppError) as raised:
            governance.queue_policy_create(db, control, ws_ctx(), "gw-1", cedar)
        assert raised.value.code == "governance.guardrail_required"
    finally:
        db.close()


def test_guardrail_policy_create_runs_with_the_policy_member_and_lists_its_kind():
    control = GuardrailControl()
    statement = _head("redactOutput") + (
        WHEN_EMAIL
    )
    db = SessionLocal()
    try:
        op = governance.queue_policy_create(
            db,
            control,
            ws_ctx(),
            "gw-1",
            PolicyCreateRequest(
                expected_gateway_updated_at=control.gateway["updatedAt"],
                name="mask_email",
                authorization_model="guardrail",
                statement=statement,
            ),
        )
        governance.run_policy_change(op["id"], control=control, iam=FakeIam())
        db.expire_all()
        assert db.get(PolicyChange, op["id"]).status == "succeeded"
    finally:
        db.close()
    [created] = control.policies.values()
    assert created["definition"] == {"policy": {"statement": statement}}
    view = governance.policies_view(control, "gw-1")
    [row] = view["policies"]
    assert (row["kind"], row["effect"], row["actions"]) == (
        "guardrail", "redactOutput", ["crm___lookup_customer"],
    )


def test_a_failed_policy_keeps_its_status_reasons_structured():
    control = GuardrailControl()

    def failing_create(**kwargs):
        detail = FakeControl.create_policy(control, **kwargs)
        control.policies[detail["policyId"]].update(
            status="CREATE_FAILED",
            statusReasons=[
                "Gateway target 'crm' is an HTTP target; a redactOutput policy applies only "
                "to the actions of inference and MCP targets."
            ],
        )
        return detail

    control.create_policy = failing_create
    db = SessionLocal()
    try:
        op = governance.queue_policy_create(
            db,
            control,
            ws_ctx(),
            "gw-1",
            PolicyCreateRequest(
                expected_gateway_updated_at=control.gateway["updatedAt"],
                name="mask_email",
                statement=_head("redactOutput")
                + WHEN_EMAIL,
            ),
        )
        governance.run_policy_change(op["id"], control=control, iam=FakeIam())
        db.expire_all()
        change = db.get(PolicyChange, op["id"])
        assert change.status == "failed"
        assert change.after["failure"]["status"] == "CREATE_FAILED"
        assert "HTTP target" in change.after["failure"]["status_reasons"][0]
    finally:
        db.close()


def test_policy_update_validates_against_the_other_policies():
    control = GuardrailControl()
    control.policies["p-1"] = {
        "policyId": "p-1",
        "policyEngineId": "pe-1",
        "name": "mask_email",
        "definition": {"policy": {"statement": _head("redactOutput") + WHEN_EMAIL}},
        "enforcementMode": "LOG_ONLY",
        "status": "ACTIVE",
        "updatedAt": control._tick(),
    }
    db = SessionLocal()
    try:
        bad = PolicyUpdateRequest(
            expected_gateway_updated_at=control.gateway["updatedAt"],
            expected_policy_updated_at=control.policies["p-1"]["updatedAt"],
            statement=_head("redactOutput")
            + WHEN_EMAIL.replace("SensitiveInformation", "PromptAttack").replace(
                '"EMAIL"', '"JAILBREAK"'
            ),
        )
        with pytest.raises(AppError) as raised:
            governance.queue_policy_update(db, control, ws_ctx(), "gw-1", "p-1", bad)
        assert raised.value.code == "governance.guardrail_invalid"
    finally:
        db.close()


def test_draft_request_renders_and_validates():
    control = GuardrailControl()
    result = policy_guardrails.draft_view(
        control,
        "gw-1",
        GuardrailDraftRequest(
            effect="redactInput",
            action="crm___lookup_customer",
            check="BedrockGuardrails::SensitiveInformation",
            categories=["EMAIL", "PHONE"],
            paths=["$.note"],
        ),
    )
    assert result["validation"]["valid"], result["validation"]
    assert result["statement"].startswith("redactInput(\n  principal,")
    expected = 'BedrockGuardrails::SensitiveInformation(["EMAIL", "PHONE"], ["$.note"])'
    assert f"{expected}.count() > 0" in (
        result["statement"]
    )


# ---------------------------------------------------------------------------
# outcomes
# ---------------------------------------------------------------------------


def test_outcomes_and_ledger_reasons():
    assert policy_guardrails.outcome_from_effects(
        [("a", "RedactOutput"), ("b", "InterruptOutput")]
    ) == "interrupted"
    assert policy_guardrails.outcome_from_effects([("a", "PERMIT")]) is None
    reason = policy_guardrails.guardrail_reason("redacted_output", "p-1 EMAIL")
    assert policy_guardrails.guardrail_from_reason(reason) == "redacted_output"
    assert policy_guardrails.guardrail_from_reason(
        "{'code': -32002, 'message': "
        "'Output blocked by policy: Policy evaluation denied due to p-1'}"
    ) == "output_blocked"
    assert policy_guardrails.guardrail_from_reason("No policy applies") is None


def test_policy_test_outcome_resolves_interrupt_vs_suppress_and_redaction():
    control = GuardrailControl()
    for policy_id, effect in (("p-int", "interruptOutput"), ("p-red", "redactOutput")):
        control.policies[policy_id] = {
            "policyId": policy_id,
            "policyEngineId": "pe-1",
            "name": policy_id,
            "definition": {"policy": {"statement": _head(effect) + WHEN_EMAIL}},
            "enforcementMode": "ACTIVE",
            "status": "ACTIVE",
        }
    blocked = policy_guardrails.policy_test_outcome(
        control, "pe-1", "crm___lookup_customer", blocked_policy_id="p-int"
    )
    assert blocked["outcome"] == "interrupted"
    masked = policy_guardrails.policy_test_outcome(
        control, "pe-1", "crm___lookup_customer", result_text="contact {EMAIL} today"
    )
    assert masked == {"outcome": "redacted_output", "policy_ids": ["p-red"], "labels": ["EMAIL"]}
    assert policy_guardrails.policy_test_outcome(
        control, "pe-1", "other___tool", result_text="contact {EMAIL} today"
    ) is None
    assert policy_guardrails.policy_test_outcome(
        control, "pe-1", "crm___lookup_customer", result_text="no masks"
    ) is None
