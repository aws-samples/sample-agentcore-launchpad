"""AgentCore Policy guardrails: providers on a Policy Engine, and guardrail policies.

Two layers protect content in Launchpad, and they are complementary:

* the platform PII guardrail (``services/guardrail.py``) runs Bedrock
  ``ApplyGuardrail`` on the prompt and the final answer inside the invoke chain;
* **Policy guardrails** (this module) run at the AgentCore Gateway, on the traffic
  that passes through it — MCP tool calls and results, inference targets — so
  they cover tool traffic the agent code never sees screened.

A guardrail policy names a guardrail *check* in its condition
(``BedrockGuardrails::SensitiveInformation([...], [...])``) and one of four
effects: ``suppressOutput`` (hold the response, deny it whole), ``interruptOutput``
(end a streamed response), ``redactOutput`` (mask findings in the response) and
``redactInput`` (mask findings in the request before the target sees it). Checks
come from the providers registered on the engine: the built-in
``BedrockGuardrails`` and the third-party providers below. Every rule this module
enforces locally was either documented or measured against the live service
(2026-12-02, an isolated spike gateway): the service stays authoritative and its
``ValidationException`` / ``statusReasons`` are surfaced as-is when it disagrees.
"""

import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.orm import Session

from app.core import url_credentials
from app.core.errors import AppError
from app.services.agentcore import policy as policy_api

GUARDRAIL_EFFECTS = policy_api.GUARDRAIL_EFFECTS
OUTPUT_EFFECTS = ("suppressOutput", "interruptOutput", "redactOutput")
REDACT_EFFECTS = ("redactOutput", "redactInput")
# interruptOutput / redactOutput / redactInput act only on inference and MCP targets;
# an HTTP target (Runtime, passthrough) takes suppressOutput only.
STREAMING_EFFECTS = ("interruptOutput", "redactOutput", "redactInput")
BUILTIN_PROVIDER = policy_api.BUILTIN_GUARDRAIL_PROVIDER

# Checks that report where each finding is, so the gateway can mask it — the only
# checks redactOutput / redactInput accept ("Guardrail checks for each effect").
REDACT_CHECKS = frozenset(
    {
        "BedrockGuardrails::SensitiveInformation",
        "CheckPoint::PII",
        "PromptSecurity::DataPrivacy::SensitiveData",
        "PromptSecurity::DataPrivacy::Secrets",
        "Zscaler::PII",
    }
)

# Third-party guardrail reference: provider ID → registration facts. ``hosts`` /
# ``host_suffix`` mirror the documented URL rules so a typo fails before the engine
# goes UPDATE_FAILED; the service re-checks every URL itself.
THIRD_PARTY_PROVIDERS: dict[str, dict[str, Any]] = {
    "CheckPoint": {
        "label": "Check Point AI Guardrails",
        "default_url": "https://api.lakera.ai",
        "url_required": False,
        "hosts": ("api.lakera.ai",),
        "url_hint": "https://api.lakera.ai",
        "result": "level",
        "levels": ("l1_confident", "l2_very_likely", "l3_likely", "l4_less_likely", "l5_unlikely"),
    },
    "Netskope": {
        "label": "Netskope AI Guardrails",
        "default_url": None,
        "url_required": True,
        "host_suffix": ".goskope.com",
        "url_hint": "https://<tenant>.goskope.com/api/v2",
        "result": "level",
        "levels": ("high", "medium", "low"),
    },
    "PromptSecurity": {
        "label": "Prompt Security",
        "default_url": "https://useast.prompt.security",
        "url_required": False,
        "host_suffix": ".prompt.security",
        "url_hint": "https://useast.prompt.security",
        "result": "score",
    },
    "Rubrik": {
        "label": "Rubrik Agent Cloud",
        "default_url": None,
        "url_required": True,
        "url_hint": "https://webhooks.air-prod.predibase.com/…",
        "result": "score",
    },
    "Zscaler": {
        "label": "Zscaler AI Guard",
        "default_url": "https://api.zseclipse.net",
        "url_required": False,
        "host_pattern": r"^api(\.[a-z0-9-]+)?\.zseclipse\.net$",
        "url_hint": "https://api.zseclipse.net",
        "result": "score",
    },
}
PROVIDER_LABELS = {BUILTIN_PROVIDER: "Amazon Bedrock Guardrails"} | {
    pid: meta["label"] for pid, meta in THIRD_PARTY_PROVIDERS.items()
}
# AgentCore Identity API-key credential providers Launchpad creates for a vendor key.
KEY_PROVIDER_PREFIX = "lp-guardrail-"

_SETTLED_ENGINE_STATUSES = ("ACTIVE", "UPDATE_FAILED")
_INFERENCE_OPERATIONS = (
    "POST:/v1/chat/completions",
    "POST:/v1/responses",
    "POST:/v1/messages",
    "POST:/model/{model}/invoke-with-response-stream",
    "POST:/model/{model}/invoke",
)
# Recommended data paths ("Recommended data paths" + "Choose data paths for request
# masking"); keyed by the operation suffix of an inference action.
_INFERENCE_OUTPUT_PATHS = {
    "POST:/v1/chat/completions": ["$.choices[*].message.content"],
    "POST:/v1/responses": ["$.output[?@.type=='message'].content[*].text"],
    "POST:/v1/messages": ["$.content[*].text"],
    # Anthropic Claude through Bedrock Runtime; other model families read other fields
    "POST:/model/{model}/invoke-with-response-stream": ["$.content[*].text"],
    "POST:/model/{model}/invoke": ["$.content[*].text"],
}
_INFERENCE_INPUT_PATHS = {
    "POST:/v1/chat/completions": ["$.messages[-1].content"],
    "POST:/v1/messages": ["$.messages[-1].content"],
}
MCP_OUTPUT_PATHS = ["$.result.content[*].text"]


# ---------------------------------------------------------------------------
# Statement parsing
# ---------------------------------------------------------------------------

_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_ANNOTATION_RE = re.compile(r'^\s*@[A-Za-z_][A-Za-z0-9_]*\s*\(\s*"[^"]*"\s*\)', re.S)
_EFFECT_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_ACTION_RE = re.compile(r'AgentCore::Action::"([^"]+)"')
_GATEWAY_RE = re.compile(r'resource\s*(?:==|in)\s*AgentCore::Gateway::"([^"]+)"')
_ACTION_SCOPED_RE = re.compile(r"\baction\s*(?:==|in)\s*")
_CHECK_RE = re.compile(r"(?<![A-Za-z0-9_:])([A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)+)\s*\(")
_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


@dataclass
class ParsedCheck:
    name: str
    provider: str
    args: list[str]
    categories: list[str] | None = None
    profile: str | None = None
    paths: list[str] = field(default_factory=list)

    def out(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "categories": self.categories,
            "profile": self.profile,
            "paths": self.paths,
        }


@dataclass
class ParsedStatement:
    effect: str | None
    actions: list[str]
    action_scoped: bool
    gateway_arns: list[str]
    checks: list[ParsedCheck]
    guardrails_block: bool
    uses_unless: bool
    uses_temporal: bool

    @property
    def guardrail(self) -> bool:
        return self.effect in GUARDRAIL_EFFECTS or self.guardrails_block or bool(self.checks)


def _strip_comments(statement: str) -> str:
    return _LINE_COMMENT_RE.sub("", statement or "")


def _matching(text: str, start: int, opener: str = "(", closer: str = ")") -> int:
    """Index of the bracket closing the one at ``start`` (quote-aware), or -1."""
    depth = 0
    in_string = False
    index = start
    while index < len(text):
        char = text[index]
        if in_string:
            if char == "\\":
                index += 2
                continue
            if char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _split_args(text: str) -> list[str]:
    """Top-level comma split (brackets, parens and strings kept whole)."""
    args: list[str] = []
    depth = 0
    in_string = False
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            current.append(char)
            if char == "\\" and index + 1 < len(text):
                current.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            current.append(char)
        elif char in "([{":
            depth += 1
            current.append(char)
        elif char in ")]}":
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail:
        args.append(tail)
    return args


def _list_items(arg: str) -> list[str] | None:
    """``["A", "B"]`` → ``["A", "B"]``; bare references are kept as written."""
    arg = arg.strip()
    if not (arg.startswith("[") and arg.endswith("]")):
        return None
    items = []
    for item in _split_args(arg[1:-1]):
        match = _STRING_RE.fullmatch(item.strip())
        items.append(match.group(1) if match else item.strip())
    return items


def parse_statement(statement: str) -> ParsedStatement:
    code = _strip_comments(statement)
    body = code
    while True:
        annotation = _ANNOTATION_RE.match(body)
        if not annotation:
            break
        body = body[annotation.end():]
    effect_match = _EFFECT_RE.match(body)
    effect = effect_match.group(1) if effect_match else None
    scope = ""
    condition = body
    if effect_match:
        open_index = effect_match.end() - 1
        close_index = _matching(body, open_index)
        if close_index > 0:
            scope = body[open_index + 1 : close_index]
            condition = body[close_index + 1 :]
    checks: list[ParsedCheck] = []
    for match in _CHECK_RE.finditer(condition):
        name = match.group(1)
        if name.startswith("AgentCore::"):
            continue
        open_index = match.end() - 1
        close_index = _matching(condition, open_index)
        if close_index < 0:
            continue
        args = _split_args(condition[open_index + 1 : close_index])
        check = ParsedCheck(name=name, provider=name.split("::", 1)[0], args=args)
        if len(args) >= 2:
            first = args[0].strip()
            listed = _list_items(first)
            if listed is not None:
                check.categories = listed
            else:
                profile = _STRING_RE.fullmatch(first)
                check.profile = profile.group(1) if profile else first
            check.paths = _list_items(args[1]) or [args[1].strip()]
        elif len(args) == 1:
            check.paths = _list_items(args[0]) or [args[0].strip()]
        checks.append(check)
    return ParsedStatement(
        effect=effect,
        actions=list(dict.fromkeys(_ACTION_RE.findall(scope))),
        action_scoped=bool(_ACTION_SCOPED_RE.search(scope)),
        gateway_arns=list(dict.fromkeys(_GATEWAY_RE.findall(scope))),
        checks=checks,
        guardrails_block=bool(re.search(r"\bwhen\s+guardrails\s*\{", condition)),
        uses_unless=bool(re.search(r"\bunless\b", condition)),
        uses_temporal=bool(re.search(r"\btemporal\s*\{", condition)),
    )


def policy_kind(statement: str) -> dict[str, Any]:
    """``{kind, effect, actions}`` for the policy list (``kind``: guardrail | cedar)."""
    parsed = parse_statement(statement)
    return {
        "kind": "guardrail" if parsed.guardrail else "cedar",
        "effect": parsed.effect,
        "actions": parsed.actions,
    }


# ---------------------------------------------------------------------------
# Engine capabilities → check catalog
# ---------------------------------------------------------------------------


def _field_names(parameter: dict[str, Any] | None) -> list[str]:
    return sorted(((parameter or {}).get("fields") or {}).keys())


def check_catalog(engine: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Every guardrail check the engine offers, from its ``providerCapabilities``.

    ``result`` says how a template compares the check: ``methods`` (aggregations
    such as ``maxConfidenceScore()``), ``score`` (a ``confidenceScore`` field),
    ``level`` (a ``level`` string) or ``profile`` (``<Namespace>::Custom`` →
    ``allowed()``).
    """
    catalog: dict[str, dict[str, Any]] = {}
    providers = policy_api.policy_engine_providers(engine or {})
    for provider_id, configuration in providers.items():
        for name, capability in (configuration.get("providerCapabilities") or {}).items():
            arguments = capability.get("argumentTypes") or []
            output = capability.get("outputType") or {}
            methods = sorted((capability.get("availableMethods") or {}).keys())
            fields = _field_names(output)
            categorized = len(arguments) >= 2 and (arguments[0] or {}).get("parameterType") == "set"
            if methods == ["allowed"] or (
                len(arguments) >= 2 and (arguments[0] or {}).get("parameterType") == "string"
            ):
                result = "profile"
            elif methods:
                result = "methods"
            elif "confidenceScore" in fields:
                result = "score"
            elif "level" in fields:
                result = "level"
            else:
                result = "unknown"
            catalog[name] = {
                "name": name,
                "provider": provider_id,
                "categories": fields if categorized else [],
                "categorized": categorized,
                "methods": methods,
                "result": result,
                "redact": name in REDACT_CHECKS,
                "levels": list(THIRD_PARTY_PROVIDERS.get(provider_id, {}).get("levels") or ()),
            }
    return dict(sorted(catalog.items()))


# ---------------------------------------------------------------------------
# Targets and actions
# ---------------------------------------------------------------------------


def _target_protocol(target: dict[str, Any] | None) -> str:
    from app.services.governance import target_kind

    if not target:
        return "unknown"
    return target_kind(target)["protocol"]


def effects_for_protocol(protocol: str) -> list[str]:
    if protocol == "http":
        return ["suppressOutput"]
    return list(GUARDRAIL_EFFECTS)


_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _string_properties(schema: dict[str, Any] | None) -> list[str]:
    properties = (schema or {}).get("properties") or {}
    return [
        name
        for name, spec in properties.items()
        if isinstance(spec, dict)
        and spec.get("type") == "string"
        and _IDENTIFIER_RE.fullmatch(name)
    ]


def suggested_paths(
    effect: str, action: str, protocol: str, input_schema: dict[str, Any] | None = None
) -> list[str]:
    operation = action.split("___", 1)[1] if "___" in action else ""
    if protocol == "inference":
        table = _INFERENCE_INPUT_PATHS if effect == "redactInput" else _INFERENCE_OUTPUT_PATHS
        return list(table.get(operation, []))
    if protocol in ("mcp", "unknown"):
        if effect == "redactInput":
            return [f"$.{name}" for name in _string_properties(input_schema)[:3]]
        return list(MCP_OUTPUT_PATHS)
    return []


def guardrail_actions(
    targets: list[dict[str, Any]], discovered: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Every action a guardrail policy can name, with the effects it accepts.

    MCP actions come from the discovered tool schemas; inference targets carry no
    tool schema, so each gets its candidate operations (marked ``inferred`` — a
    target serves only some of them).
    """
    by_name = {str(target.get("name") or ""): target for target in targets}
    rows: list[dict[str, Any]] = []
    for action in discovered:
        target = by_name.get(action.get("target_name") or "")
        protocol = _target_protocol(target)
        rows.append(
            {
                "name": action["name"],
                "target_name": action.get("target_name"),
                "protocol": protocol,
                "inferred": False,
                "effects": effects_for_protocol(protocol),
                "paths": {
                    effect: suggested_paths(
                        effect, action["name"], protocol, action.get("input_schema")
                    )
                    for effect in GUARDRAIL_EFFECTS
                },
            }
        )
    for target in targets:
        protocol = _target_protocol(target)
        if protocol != "inference":
            continue
        for operation in _INFERENCE_OPERATIONS:
            name = f"{target.get('name')}___{operation}"
            rows.append(
                {
                    "name": name,
                    "target_name": target.get("name"),
                    "protocol": protocol,
                    "inferred": True,
                    "effects": effects_for_protocol(protocol),
                    "paths": {
                        effect: suggested_paths(effect, name, protocol)
                        for effect in GUARDRAIL_EFFECTS
                    },
                }
            )
    return rows


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _issue(rule: str, message: str, **params: Any) -> dict[str, Any]:
    """One validation finding. ``rule`` is a rule id (`guardrail.*`), not an error
    envelope code: the console words it from `v2.governance.guardrails.issue.*`; the
    one envelope that carries these is `governance.guardrail_invalid`."""
    return dict(code=rule, message=message, params=params)


def _failed_providers(engine: dict[str, Any] | None) -> dict[str, str]:
    """Provider ID → status reason while the engine is ``UPDATE_FAILED``/``CREATE_FAILED``."""
    if not engine or not str(engine.get("status") or "").endswith("_FAILED"):
        return {}
    failed: dict[str, str] = {}
    for reason in engine.get("statusReasons") or []:
        provider, _, _rest = str(reason).partition(":")
        if provider in PROVIDER_LABELS:
            failed[provider] = str(reason)
    return failed


def validate_statement(
    statement: str,
    *,
    gateway: dict[str, Any],
    engine: dict[str, Any] | None,
    targets: list[dict[str, Any]],
    policies: list[dict[str, Any]] | None = None,
    exclude_policy_id: str | None = None,
) -> dict[str, Any]:
    """Local guardrail checks for one statement against this gateway and engine.

    A plain Cedar statement is not checked here (``guardrail: false``, valid): the
    service's own analysis covers it. Errors are the rules the service is
    documented (or was measured) to reject with; warnings are the documented traps
    that still create a policy but change what it does.
    """
    parsed = parse_statement(statement)
    result: dict[str, Any] = {
        "guardrail": parsed.guardrail,
        "effect": parsed.effect,
        "actions": parsed.actions,
        "checks": [check.out() for check in parsed.checks],
        "errors": [],
        "warnings": [],
        "valid": True,
        "validation_mode": policy_api.validation_mode(guardrail=parsed.guardrail),
    }
    if not parsed.guardrail:
        return result
    errors: list[dict[str, Any]] = result["errors"]
    warnings: list[dict[str, Any]] = result["warnings"]
    effect = parsed.effect or ""
    guardrail_effect = effect in GUARDRAIL_EFFECTS

    if guardrail_effect:
        if not parsed.actions:
            errors.append(
                _issue(
                    "guardrail.actions_required",
                    f"A {effect} policy must name its actions "
                    '(action == AgentCore::Action::"<target>___<action>")',
                    effect=effect,
                )
            )
        if not parsed.gateway_arns:
            errors.append(
                _issue(
                    "guardrail.gateway_required",
                    f"A {effect} policy must name its gateway "
                    '(resource == AgentCore::Gateway::"<arn>")',
                    effect=effect,
                )
            )
        if not parsed.checks:
            errors.append(
                _issue(
                    "guardrail.checks_required",
                    f"A {effect} policy's condition consists of guardrail checks; none was found",
                    effect=effect,
                )
            )
        if parsed.uses_unless or parsed.uses_temporal:
            errors.append(
                _issue(
                    "guardrail.condition_not_guardrail",
                    f"A {effect} policy's condition may only contain guardrail checks "
                    "(no unless or temporal conditions)",
                    effect=effect,
                )
            )
    for arn in parsed.gateway_arns:
        if arn != gateway.get("gatewayArn"):
            errors.append(
                _issue(
                    "guardrail.gateway_mismatch",
                    f"The policy names gateway {arn}, not this gateway",
                    arn=arn,
                )
            )

    catalog = check_catalog(engine)
    registered = set(policy_api.policy_engine_providers(engine or {}))
    failed = _failed_providers(engine)
    for check in parsed.checks:
        if check.provider not in registered:
            errors.append(
                _issue(
                    "guardrail.provider_not_registered",
                    f"{check.provider} is not registered on this Policy Engine; register it "
                    "under Guardrail providers first",
                    provider=check.provider,
                    check=check.name,
                )
            )
            continue
        if check.provider in failed:
            warnings.append(
                _issue(
                    "guardrail.provider_failed",
                    f"{check.provider}'s registration failed ({failed[check.provider]}); a "
                    "check that cannot reach its provider denies the request (fail closed)",
                    provider=check.provider,
                    reason=failed[check.provider],
                )
            )
        capability = catalog.get(check.name)
        if capability is None:
            errors.append(
                _issue(
                    "guardrail.unknown_check",
                    f"{check.name} is not a check that {check.provider} offers",
                    check=check.name,
                    provider=check.provider,
                )
            )
            continue
        if capability["categorized"] and check.categories:
            allowed = set(capability["categories"])
            for category in check.categories:
                if category not in allowed:
                    errors.append(
                        _issue(
                            "guardrail.unknown_category",
                            f"Invalid category '{category}' for {check.name}",
                            check=check.name,
                            category=category,
                            allowed=capability["categories"],
                        )
                    )
        if not check.paths or not any(path for path in check.paths):
            errors.append(
                _issue(
                    "guardrail.paths_required",
                    f"{check.name} needs at least one data path to read",
                    check=check.name,
                )
            )
        if effect in REDACT_EFFECTS:
            if not capability["redact"]:
                errors.append(
                    _issue(
                        "guardrail.redact_unsupported_check",
                        f"{effect} is not supported for the guardrails capability "
                        f"'{check.name}': only checks that report where they find content "
                        "can mask it",
                        effect=effect,
                        check=check.name,
                    )
                )
            elif not check.categories:
                errors.append(
                    _issue(
                        "guardrail.redact_needs_category",
                        f"A {effect} check must name at least one category",
                        effect=effect,
                        check=check.name,
                    )
                )
        if effect == "redactInput":
            for path in check.paths:
                if "[*]" in path or "[?" in path or path.startswith("context.output"):
                    warnings.append(
                        _issue(
                            "guardrail.redact_input_multi_value",
                            f"{path} can resolve to several values (or not to the request); "
                            "the gateway then denies the request instead of masking it",
                            path=path,
                        )
                    )

    targets_by_name = {str(target.get("name") or ""): target for target in targets}
    for action in parsed.actions:
        target_name = action.split("___", 1)[0] if "___" in action else ""
        target = targets_by_name.get(target_name)
        if target is None:
            warnings.append(
                _issue(
                    "guardrail.action_unknown",
                    f"No target named '{target_name}' on this gateway serves {action}",
                    action=action,
                )
            )
            continue
        protocol = _target_protocol(target)
        if protocol == "http" and effect in STREAMING_EFFECTS:
            errors.append(
                _issue(
                    "guardrail.http_target",
                    f"Gateway target '{target_name}' is an HTTP target; a {effect} policy "
                    "applies only to the actions of inference and MCP targets (use suppressOutput)",
                    target=target_name,
                    effect=effect,
                )
            )
        if protocol in ("mcp", "unknown") and effect in OUTPUT_EFFECTS:
            for check in parsed.checks:
                for path in check.paths:
                    if not (path.startswith("$.result") or path.startswith("context.output.")):
                        warnings.append(
                            _issue(
                                "guardrail.output_path_unusual",
                                f"{path} does not read an MCP tool result "
                                "($.result.content[*].text or context.output.<field>); "
                                "a check that finds no text denies the response",
                                path=path,
                            )
                        )

    if effect == "redactOutput" and policies:
        for other in policies:
            if exclude_policy_id and other.get("id") == exclude_policy_id:
                continue
            other_parsed = parse_statement(other.get("statement") or "")
            if other_parsed.effect != "suppressOutput":
                continue
            shared = sorted(set(other_parsed.actions) & set(parsed.actions))
            if shared:
                warnings.append(
                    _issue(
                        "guardrail.redact_with_suppress",
                        f"Policy {other.get('name')} applies suppressOutput to "
                        f"{', '.join(shared)}: "
                        "the gateway then holds the response and this redactOutput policy denies "
                        "it instead of masking",
                        policy=other.get("name"),
                        actions=shared,
                    )
                )
    result["valid"] = not errors
    return result


def assert_valid(result: dict[str, Any]) -> None:
    if result.get("guardrail") and result.get("errors"):
        raise AppError(
            "governance.guardrail_invalid",
            "; ".join(issue["message"] for issue in result["errors"])[:1000],
            {"errors": result["errors"], "warnings": result["warnings"]},
            status_code=422,
        )


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def _cedar_list(values: list[str]) -> str:
    return "[" + ", ".join(f'"{value}"' for value in values) + "]"


def _paths_literal(paths: list[str]) -> str:
    # `$…` paths are string literals; `context.…` field paths are bare references
    items = (path if path.startswith("context.") else f'"{path}"' for path in paths)
    return "[" + ", ".join(items) + "]"


def render_condition(
    check: str,
    capability: dict[str, Any] | None,
    *,
    effect: str,
    categories: list[str],
    paths: list[str],
    threshold: str = "0.5",
    level: str | None = None,
    profile: str | None = None,
) -> str:
    """One guardrail-check condition, compared the way its result type allows."""
    capability = capability or {"result": "methods", "methods": ["count"], "categorized": True}
    result = capability.get("result")
    methods = capability.get("methods") or []
    data = _paths_literal(paths)
    if result == "profile":
        if not profile:
            raise AppError(
                "governance.guardrail_profile_required",
                f"{check} is a profile check: name the provider profile",
                status_code=422,
            )
        return f'!{check}("{profile}", {data}).allowed()'
    if capability.get("categorized"):
        if not categories:
            raise AppError(
                "governance.guardrail_categories_required",
                f"{check} needs at least one category",
                status_code=422,
            )
        call = f"{check}({_cedar_list(categories)}, {data})"
        if effect in REDACT_EFFECTS or ("maxConfidenceScore" not in methods and "count" in methods):
            return f"{call}.count() > 0"
        if "maxConfidenceScore" in methods:
            return f'{call}.maxConfidenceScore().greaterThan(decimal("{threshold}"))'
        return f"{call}.categories().containsAny({_cedar_list(categories)})"
    call = f"{check}({data})"
    if result == "level":
        chosen = level or (capability.get("levels") or ["high"])[0]
        return f'{call}.level == "{chosen}"'
    return f'{call}.confidenceScore.greaterThan(decimal("{threshold}"))'


def render_statement(
    *,
    effect: str,
    action: str,
    gateway_arn: str,
    condition: str,
) -> str:
    return (
        f"{effect}(\n"
        "  principal,\n"
        f'  action == AgentCore::Action::"{action}",\n'
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        ")\n"
        "when guardrails {\n"
        f"  {condition}\n"
        "};"
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _credential_view(configuration: dict[str, Any]) -> dict[str, Any]:
    credential = configuration.get("credentialProvider") or {}
    if "iam" in credential:
        return {"type": "iam", "arn": None, "name": None, "launchpad_managed": False}
    arn = str((credential.get("apiKey") or {}).get("arn") or "")
    name = arn.rsplit("/", 1)[-1] if arn else None
    return {
        "type": "api_key" if arn else "unknown",
        "arn": arn or None,
        "name": name,
        "launchpad_managed": bool(name and name.startswith(KEY_PROVIDER_PREFIX)),
    }


def provider_views(engine: dict[str, Any] | None) -> list[dict[str, Any]]:
    failed = _failed_providers(engine)
    views = []
    for provider_id, configuration in policy_api.policy_engine_providers(engine or {}).items():
        meta = THIRD_PARTY_PROVIDERS.get(provider_id, {})
        views.append(
            {
                "id": provider_id,
                "label": PROVIDER_LABELS.get(provider_id, provider_id),
                "builtin": provider_id == BUILTIN_PROVIDER,
                "url": configuration.get("url"),
                "default_url": meta.get("default_url"),
                "credential": _credential_view(configuration),
                "window_size": (configuration.get("settings") or {}).get("windowSize"),
                "checks": sorted((configuration.get("providerCapabilities") or {}).keys()),
                "failed": provider_id in failed,
                "status_reason": failed.get(provider_id),
            }
        )
    views.sort(key=lambda view: (not view["builtin"], view["id"]))
    return views


def available_providers(engine: dict[str, Any] | None) -> list[dict[str, Any]]:
    registered = set(policy_api.policy_engine_providers(engine or {}))
    return [
        {
            "id": provider_id,
            "label": meta["label"],
            "default_url": meta["default_url"],
            "url_required": meta["url_required"],
            "url_hint": meta["url_hint"],
            "redact_checks": sorted(
                name for name in REDACT_CHECKS if name.startswith(f"{provider_id}::")
            ),
            "registered": provider_id in registered,
        }
        for provider_id, meta in THIRD_PARTY_PROVIDERS.items()
    ]


def _engine_view(engine: dict[str, Any] | None) -> dict[str, Any] | None:
    if engine is None:
        return None
    from app.services.governance import iso

    return {
        "id": engine.get("policyEngineId"),
        "arn": engine.get("policyEngineArn"),
        "name": engine.get("name"),
        "status": engine.get("status"),
        "status_reasons": engine.get("statusReasons") or [],
        "updated_at": iso(engine.get("updatedAt")),
    }


def _arn_parts(arn: str) -> tuple[str, str, str]:
    parts = (arn or "").split(":")
    if len(parts) < 6:
        return "aws", "", ""
    return parts[1], parts[3], parts[4]


def guardrail_iam_preflight(
    iam: Any,
    *,
    role_arn: str | None,
    gateway_arn: str,
    third_party: bool,
) -> dict[str, Any]:
    """Can the gateway role run guardrail checks (and read vendor API keys)?

    Policy calls Bedrock Guardrails and AgentCore Identity with credentials derived
    from the gateway's execution role; a missing grant makes every request that
    reaches a check fail closed.
    """
    partition, region, account = _arn_parts(gateway_arn)
    checks: list[tuple[str, str]] = [("bedrock:InvokeGuardrailChecks", "*")]
    if third_party:
        directory = (
            f"arn:{partition}:bedrock-agentcore:{region}:{account}"
            ":workload-identity-directory/default"
        )
        checks += [
            ("bedrock-agentcore:GetWorkloadAccessToken", f"{directory}/workload-identity/policy"),
            (
                "bedrock-agentcore:GetResourceApiKey",
                f"arn:{partition}:bedrock-agentcore:{region}:{account}:token-vault/default"
                f"/apikeycredentialprovider/{KEY_PROVIDER_PREFIX}probe",
            ),
            (
                "secretsmanager:GetSecretValue",
                f"arn:{partition}:secretsmanager:{region}:{account}:secret:"
                "bedrock-agentcore-identity!default/apikey/probe",
            ),
        ]
    remediation = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": ["bedrock:InvokeGuardrailChecks"], "Resource": "*"}
        ]
        + (
            [
                {
                    "Effect": "Allow",
                    "Action": [
                        "bedrock-agentcore:GetWorkloadAccessToken",
                        "bedrock-agentcore:GetResourceApiKey",
                    ],
                    "Resource": "*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["secretsmanager:GetSecretValue"],
                    "Resource": f"arn:{partition}:secretsmanager:{region}:{account}:secret:"
                    "bedrock-agentcore-identity!default/apikey/*",
                },
            ]
            if third_party
            else []
        ),
    }
    actions = [action for action, _resource in checks]
    if not role_arn:
        return {"status": "unknown", "reason": "gateway_role_missing", "missing_actions": actions,
                "remediation": remediation}
    missing: list[str] = []
    try:
        for action, resource in checks:
            response = iam.simulate_principal_policy(
                PolicySourceArn=role_arn, ActionNames=[action], ResourceArns=[resource]
            )
            decisions = [r.get("EvalDecision") for r in response.get("EvaluationResults") or []]
            if not decisions or any(decision != "allowed" for decision in decisions):
                missing.append(action)
    except (ClientError, BotoCoreError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code")
            if isinstance(exc, ClientError)
            else type(exc).__name__
        )
        return {"status": "unknown", "reason": "simulation_denied", "operator_error": code,
                "missing_actions": actions, "remediation": remediation}
    return {
        "status": "fail" if missing else "pass",
        "reason": "role_permissions_missing" if missing else None,
        "missing_actions": missing,
        "remediation": remediation,
    }


def _attached_engine_any_status(
    control: Any, gateway: dict[str, Any]
) -> dict[str, Any] | None:
    from app.services.governance import engine_id_from_arn

    engine_id = engine_id_from_arn((gateway.get("policyEngineConfiguration") or {}).get("arn"))
    if not engine_id:
        return None
    return policy_api.find_policy_engine(control, engine_id)


def _engine_policies(control: Any, engine: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not engine:
        return []
    from app.services.governance import _statement

    rows = []
    for summary in policy_api.list_policies(control, engine["policyEngineId"]):
        detail = policy_api.get_policy(control, engine["policyEngineId"], summary["policyId"])
        rows.append(
            {
                "id": detail.get("policyId"),
                "name": detail.get("name"),
                "statement": _statement(detail),
                "enforcement_mode": detail.get("enforcementMode"),
                "status": detail.get("status"),
            }
        )
    return rows


def guardrail_catalog(control: Any, iam: Any, gateway_id: str) -> dict[str, Any]:
    """Everything the Guardrails section and the template composer need."""
    from app.services.governance import _require_gateway, discover_actions

    gateway = _require_gateway(control, gateway_id)
    engine = _attached_engine_any_status(control, gateway)
    targets = policy_api.list_gateway_target_details(control, gateway_id)
    providers = provider_views(engine)
    third_party = any(not provider["builtin"] for provider in providers)
    policies = _engine_policies(control, engine)
    return {
        "gateway": {
            "id": gateway.get("gatewayId"),
            "arn": gateway.get("gatewayArn"),
            "name": gateway.get("name"),
            "status": gateway.get("status"),
        },
        "engine": _engine_view(engine),
        "providers": providers,
        "available_providers": available_providers(engine),
        "checks": list(check_catalog(engine).values()),
        "effects": [
            {
                "effect": effect,
                "phase": "input" if effect == "redactInput" else "output",
                "redact_only_checks": effect in REDACT_EFFECTS,
                "streaming": effect in STREAMING_EFFECTS,
            }
            for effect in GUARDRAIL_EFFECTS
        ],
        "actions": guardrail_actions(targets, discover_actions(targets)),
        "policies": [
            {
                "id": policy["id"],
                "name": policy["name"],
                "enforcement_mode": policy["enforcement_mode"],
                "status": policy["status"],
                **policy_kind(policy["statement"]),
            }
            for policy in policies
            if parse_statement(policy["statement"]).guardrail
        ],
        "iam": (
            guardrail_iam_preflight(
                iam,
                role_arn=gateway.get("roleArn"),
                gateway_arn=str(gateway.get("gatewayArn") or ""),
                third_party=third_party,
            )
            if engine is not None
            else None
        ),
    }


def validate_for_gateway(
    control: Any,
    gateway: dict[str, Any],
    statement: str,
    *,
    exclude_policy_id: str | None = None,
) -> dict[str, Any]:
    """`validate_statement` with the live engine, targets and policies of a gateway."""
    if not policy_api.is_guardrail_statement(statement) and not parse_statement(statement).checks:
        return validate_statement(statement, gateway=gateway, engine=None, targets=[])
    engine = _attached_engine_any_status(control, gateway)
    targets = policy_api.list_gateway_target_details(control, gateway["gatewayId"])
    return validate_statement(
        statement,
        gateway=gateway,
        engine=engine,
        targets=targets,
        policies=_engine_policies(control, engine),
        exclude_policy_id=exclude_policy_id,
    )


def validate_view(
    control: Any, gateway_id: str, statement: str, policy_id: str | None = None
) -> dict[str, Any]:
    from app.services.governance import _require_gateway

    return validate_for_gateway(
        control, _require_gateway(control, gateway_id), statement, exclude_policy_id=policy_id
    )


def draft_view(control: Any, gateway_id: str, request: Any) -> dict[str, Any]:
    """Render a template statement from the composer's choices and validate it."""
    from app.services.governance import _require_gateway

    gateway = _require_gateway(control, gateway_id)
    engine = _attached_engine_any_status(control, gateway)
    capability = check_catalog(engine).get(request.check)
    condition = render_condition(
        request.check,
        capability,
        effect=request.effect,
        categories=list(request.categories),
        paths=list(request.paths),
        threshold=request.threshold,
        level=request.level,
        profile=request.profile,
    )
    statement = render_statement(
        effect=request.effect,
        action=request.action,
        gateway_arn=str(gateway.get("gatewayArn") or ""),
        condition=condition,
    )
    return {
        "statement": statement,
        "validation": validate_for_gateway(control, gateway, statement),
    }


# ---------------------------------------------------------------------------
# Provider mutations
# ---------------------------------------------------------------------------


def validate_provider_url(provider_id: str, url: str) -> None:
    """The documented URL rules: absolute https, no port/credentials/whitespace, an
    allowed host. The service re-validates (``URL host is not an endpoint of this
    provider``); failing here keeps a typo from reaching UpdatePolicyEngine."""
    meta = THIRD_PARTY_PROVIDERS[provider_id]

    def invalid(reason: str) -> AppError:
        return AppError(
            "governance.guardrail_provider_url_invalid",
            f"{url_credentials.mask_url(url)!r} is not a valid {provider_id} URL: {reason}",
            {"provider": provider_id, "reason": reason, "hint": meta["url_hint"]},
            status_code=422,
        )

    if any(char.isspace() for char in url):
        raise invalid("whitespace")
    parts = url_credentials.split_url(url)
    if parts is None or parts.scheme != "https" or not parts.hostname:
        raise invalid("must be an absolute https URL")
    if parts.username or parts.password:
        raise invalid("must not carry credentials")
    if parts.port is not None:
        raise invalid("must not set a port")
    host = parts.hostname.lower()
    hosts = meta.get("hosts")
    if hosts and host not in hosts:
        raise invalid(f"host must be {' or '.join(hosts)}")
    suffix = meta.get("host_suffix")
    if suffix and not host.endswith(suffix):
        raise invalid(f"host must be a subdomain of {suffix.lstrip('.')}")
    pattern = meta.get("host_pattern")
    if pattern and not re.fullmatch(pattern, host):
        raise invalid("host is not an endpoint of this provider")


def _provider_engine(control: Any, gateway: dict[str, Any]) -> dict[str, Any]:
    engine = _attached_engine_any_status(control, gateway)
    if engine is None:
        raise AppError(
            "governance.policy_engine_missing",
            "Attach a Policy Engine before registering guardrail providers",
            status_code=409,
        )
    if engine.get("status") not in _SETTLED_ENGINE_STATUSES:
        raise AppError(
            "governance.policy_not_settled",
            f"Policy Engine is {engine.get('status')}; wait for it to settle",
            {"status_reasons": engine.get("statusReasons") or []},
            status_code=409,
        )
    return engine


def _key_provider_name(provider_id: str, engine_id: str) -> str:
    # unique per registration, so a rotation that the vendor rejects can fall back
    # to the key that still works (an in-place update would already have replaced it)
    suffix = secrets.token_hex(3)
    base = f"{KEY_PROVIDER_PREFIX}{provider_id.lower()}-{engine_id.lower()}"
    return f"{base[: 128 - len(suffix) - 1]}-{suffix}"


def _provider_result(engine: dict[str, Any], provider_id: str) -> dict[str, Any]:
    views = {view["id"]: view for view in provider_views(engine)}
    return {
        "engine": _engine_view(engine),
        "provider": views.get(provider_id),
        "providers": list(views.values()),
    }


class ProviderRejected(RuntimeError):
    """The vendor (or the engine) rejected a provider registration."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons) or "provider registration failed")
        self.reasons = reasons


def put_provider(
    db: Session,
    control: Any,
    workspace_id: str,
    gateway_id: str,
    provider_id: str,
    request: Any,
) -> dict[str, Any]:
    """Register (or re-key / re-point) one third-party provider on the attached engine.

    The engine verifies the key with a test request to the vendor. When the vendor
    rejects it the engine lands ``UPDATE_FAILED``, which would also block every
    other policy change on the gateway, so the previous working state is restored
    (a new provider is removed again, a changed one goes back to its old key and
    URL) and the vendor's reason is returned with ``registered: false``.
    """
    from app.services.governance import (
        _assert_shared_for_mutation,
        _assert_updated_at,
        _journaled_control_call,
        _require_managed,
        invalidate_gateway_cache,
    )

    if provider_id not in THIRD_PARTY_PROVIDERS:
        raise AppError(
            "governance.guardrail_provider_builtin"
            if provider_id == BUILTIN_PROVIDER
            else "governance.guardrail_provider_unknown",
            f"{provider_id} cannot be configured here",
            status_code=400,
        )
    gateway = _require_managed(control, gateway_id)
    engine = _provider_engine(control, gateway)
    if request.expected_engine_updated_at is not None:
        _assert_updated_at(
            request.expected_engine_updated_at, engine.get("updatedAt"), "Policy Engine"
        )
    _assert_shared_for_mutation(
        control, engine["policyEngineArn"], list(request.acknowledged_gateway_ids or [])
    )
    current = policy_api.policy_engine_providers(engine).get(provider_id)
    meta = THIRD_PARTY_PROVIDERS[provider_id]
    api_key = request.api_key.get_secret_value().strip() if request.api_key is not None else None
    if current is None and not (api_key or request.credential_provider_arn):
        raise AppError(
            "governance.guardrail_provider_key_required",
            f"Registering {provider_id} needs its API key",
            status_code=422,
        )
    if request.url:
        validate_provider_url(provider_id, request.url)
    if meta["url_required"] and not request.url and (current is None or request.reset_url):
        raise AppError(
            "governance.guardrail_provider_url_required",
            f"{provider_id} has no default URL: give your tenant's URL ({meta['url_hint']})",
            {"hint": meta["url_hint"]},
            status_code=422,
        )
    previous_credential = _credential_view(current or {})
    previous_url = (current or {}).get("url")

    created_key: str | None = None
    credential_arn = request.credential_provider_arn
    if api_key:
        created_key = _key_provider_name(provider_id, engine["policyEngineId"])
        credential_arn = policy_api.put_api_key_provider(
            control,
            name=created_key,
            api_key=api_key,
            tags=dict(policy_api.MANAGED_TAGS),
        )
    requested = {
        "provider_id": provider_id,
        "credential": "new_api_key" if api_key else ("existing" if credential_arn else "unchanged"),
        "credential_provider_arn": credential_arn,
        "url": request.url,
        "reset_url": bool(request.reset_url),
    }
    before = {
        "engine": _engine_view(engine),
        "provider": _provider_result(engine, provider_id)["provider"],
    }

    def call() -> dict[str, Any]:
        policy_api.register_guardrail_provider(
            control,
            engine_id=engine["policyEngineId"],
            provider_id=provider_id,
            credential_provider_arn=credential_arn,
            url=request.url,
            reset_url=bool(request.reset_url),
        )
        settled = policy_api.wait_policy_engine_settled(control, engine["policyEngineId"])
        if settled.get("status") != "ACTIVE":
            raise ProviderRejected(list(settled.get("statusReasons") or []))
        return {"status": settled.get("status"), "status_reasons": []}

    try:
        _journaled_control_call(
            db,
            workspace_id=workspace_id,
            gateway=gateway,
            operation="guardrail_provider.put",
            before=before,
            requested=requested,
            call=call,
        )
    except ProviderRejected as rejected:
        # put the engine back the way it worked; the vendor's reasons go to the caller
        restored = False
        try:
            if current is None:
                policy_api.remove_guardrail_provider(
                    control, engine_id=engine["policyEngineId"], provider_id=provider_id
                )
            else:
                policy_api.register_guardrail_provider(
                    control,
                    engine_id=engine["policyEngineId"],
                    provider_id=provider_id,
                    credential_provider_arn=previous_credential.get("arn"),
                    url=previous_url,
                )
            settled = policy_api.wait_policy_engine_settled(control, engine["policyEngineId"])
            restored = settled.get("status") == "ACTIVE"
        except (ClientError, BotoCoreError, TimeoutError):
            settled = policy_api.get_policy_engine(control, engine["policyEngineId"])
        if created_key:
            policy_api.delete_api_key_provider(control, created_key)
        invalidate_gateway_cache()
        return {
            **_provider_result(settled, provider_id),
            "registered": False,
            "restored": restored,
            "failure_reasons": rejected.reasons,
        }
    except Exception:
        if created_key:
            policy_api.delete_api_key_provider(control, created_key)
        raise
    settled = policy_api.get_policy_engine(control, engine["policyEngineId"])
    # superseded Launchpad-owned key provider (a rotation) is no longer referenced
    if (
        credential_arn
        and previous_credential.get("launchpad_managed")
        and previous_credential.get("arn") != credential_arn
        and previous_credential.get("name")
    ):
        policy_api.delete_api_key_provider(control, previous_credential["name"])
    invalidate_gateway_cache()
    return {**_provider_result(settled, provider_id), "registered": True, "restored": False,
            "failure_reasons": []}


def delete_provider(
    db: Session,
    control: Any,
    workspace_id: str,
    gateway_id: str,
    provider_id: str,
    request: Any,
) -> dict[str, Any]:
    from app.services.governance import (
        _assert_shared_for_mutation,
        _assert_updated_at,
        _journaled_control_call,
        _require_managed,
        invalidate_gateway_cache,
    )

    if provider_id not in THIRD_PARTY_PROVIDERS:
        raise AppError(
            "governance.guardrail_provider_builtin"
            if provider_id == BUILTIN_PROVIDER
            else "governance.guardrail_provider_unknown",
            f"{provider_id} cannot be removed",
            status_code=400,
        )
    gateway = _require_managed(control, gateway_id)
    engine = _provider_engine(control, gateway)
    if request.expected_engine_updated_at is not None:
        _assert_updated_at(
            request.expected_engine_updated_at, engine.get("updatedAt"), "Policy Engine"
        )
    _assert_shared_for_mutation(
        control, engine["policyEngineArn"], list(request.acknowledged_gateway_ids or [])
    )
    current = policy_api.policy_engine_providers(engine).get(provider_id)
    if current is None:
        return {**_provider_result(engine, provider_id), "removed": False}
    in_use = [
        policy["name"]
        for policy in _engine_policies(control, engine)
        if any(
            check.provider == provider_id
            for check in parse_statement(policy["statement"]).checks
        )
    ]
    if in_use:
        raise AppError(
            "governance.guardrail_provider_in_use",
            f"{provider_id} is still called by {', '.join(in_use)}; "
            "delete or update those policies first",
            {"policies": in_use},
            status_code=409,
        )
    credential = _credential_view(current)

    def call() -> dict[str, Any]:
        policy_api.remove_guardrail_provider(
            control, engine_id=engine["policyEngineId"], provider_id=provider_id
        )
        settled = policy_api.wait_policy_engine_settled(control, engine["policyEngineId"])
        return {
            "status": settled.get("status"),
            "status_reasons": settled.get("statusReasons") or [],
        }

    _journaled_control_call(
        db,
        workspace_id=workspace_id,
        gateway=gateway,
        operation="guardrail_provider.delete",
        before={
            "engine": _engine_view(engine),
            "provider": _provider_result(engine, provider_id)["provider"],
        },
        requested={"provider_id": provider_id},
        call=call,
    )
    if credential.get("launchpad_managed") and credential.get("name"):
        policy_api.delete_api_key_provider(control, credential["name"])
    invalidate_gateway_cache()
    settled = policy_api.get_policy_engine(control, engine["policyEngineId"])
    return {**_provider_result(settled, provider_id), "removed": True}


# ---------------------------------------------------------------------------
# Outcomes (spans, decision rows)
# ---------------------------------------------------------------------------

# `aws.agentcore.policy.effects` values (captured live 2026-12-02) → outcome label
EFFECT_OUTCOMES = {
    "InterruptOutput": "interrupted",
    "SuppressOutput": "suppressed",
    "RedactOutput": "redacted_output",
    "RedactInput": "redacted_input",
}
_OUTCOME_ORDER = ("interrupted", "suppressed", "redacted_input", "redacted_output")


def outcome_from_effects(effects: list[tuple[str, str]]) -> str | None:
    """The strongest guardrail outcome among ``(policy id, effect)`` tuples."""
    found = {EFFECT_OUTCOMES[effect] for _policy, effect in effects if effect in EFFECT_OUTCOMES}
    for outcome in _OUTCOME_ORDER:
        if outcome in found:
            return outcome
    return None


def outcome_for_effect(effect: str | None) -> str | None:
    """A policy's effect keyword → the outcome it produces when it matches."""
    return {
        "interruptOutput": "interrupted",
        "suppressOutput": "suppressed",
        "redactOutput": "redacted_output",
        "redactInput": "redacted_input",
    }.get(effect or "")


GUARDRAIL_REASON_PREFIX = "guardrail:"
_GUARDRAIL_REASON_RE = re.compile(r"^guardrail:([a-z_]+)\b")


def guardrail_reason(outcome: str, detail: str) -> str:
    """The decision-ledger reason for a guardrail outcome (``guardrail:<outcome> …``)."""
    return f"{GUARDRAIL_REASON_PREFIX}{outcome} {detail}".strip()


def guardrail_from_reason(reason: str | None) -> str | None:
    """Read back the outcome a ledger reason carries (``None`` = not a guardrail)."""
    from app.services.policy_denials import parse_output_block

    match = _GUARDRAIL_REASON_RE.match(reason or "")
    if match:
        return match.group(1)
    return "output_blocked" if parse_output_block(reason or "") else None


def policy_test_outcome(
    control: Any,
    engine_id: str,
    tool: str,
    *,
    blocked_policy_id: str | None = None,
    result_text: str | None = None,
) -> dict[str, Any] | None:
    """What a guardrail did to one Policy Test call, or None.

    * a blocked result names its determining policy; that policy's effect tells an
      interrupt from a suppress (``output_blocked`` when it cannot be read);
    * a masked result carries ``{LABEL}`` masks; it counts as redacted only when an
      ACTIVE redaction policy names this tool and one of the labels it can write.
    """
    from app.services.policy_denials import redaction_labels

    if blocked_policy_id is not None or result_text is None:
        effect = None
        if blocked_policy_id:
            try:
                detail = policy_api.get_policy(control, engine_id, blocked_policy_id)
                from app.services.governance import _statement

                effect = parse_statement(_statement(detail)).effect
            except (ClientError, BotoCoreError):
                effect = None
        return {
            "outcome": outcome_for_effect(effect) or "output_blocked",
            "policy_ids": [blocked_policy_id] if blocked_policy_id else [],
            "labels": [],
        }
    if not redaction_labels(result_text):
        return None
    matched: list[tuple[str, str]] = []
    labels: set[str] = set()
    for summary in policy_api.list_policies(control, engine_id):
        detail = policy_api.get_policy(control, engine_id, summary["policyId"])
        if detail.get("enforcementMode") != "ACTIVE":
            continue
        from app.services.governance import _statement

        parsed = parse_statement(_statement(detail))
        if parsed.effect not in REDACT_EFFECTS or tool not in parsed.actions:
            continue
        categories = {c for check in parsed.checks for c in (check.categories or [])}
        found = redaction_labels(result_text, categories)
        if found:
            matched.append((str(detail.get("policyId")), str(parsed.effect)))
            labels.update(found)
    if not matched:
        return None
    effects = {effect for _policy, effect in matched}
    return {
        "outcome": "redacted_output" if "redactOutput" in effects else "redacted_input",
        "policy_ids": [policy for policy, _effect in matched],
        "labels": sorted(labels),
    }
