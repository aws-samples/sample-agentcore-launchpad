"""Managed Harness deploy method (方式B) — no build, live in seconds.

Stage mapping:
    generate  → build the CreateHarness request from the AgentSpec
    package   → skipped (no artifact for a managed harness)
    provision → reuse the shared execution role provisioned by CDK
    deploy    → CreateHarness + poll READY (idempotent on resume)
    register  → create/refresh the A2A registry record (auto-submit)
"""

import logging
import re
from typing import Any

from app.core.config import get_settings
from app.core.project_scope import current_project
from app.deployer import mounts
from app.deployer.filesystem import filesystem_configurations
from app.deployer.network import NETWORK_FROM_KEY, spec_vpc
from app.deployer.network import describe as describe_network
from app.deployer.pipeline import StageContext, StageResult, register_method
from app.harness_tool_access import gateway_target_selectors, selected_tool_patterns
from app.models.ledger import Agent
from app.models.skill_path import COPY
from app.schemas.agent import (
    DEFAULT_GPT_MAX_TOKENS,
    AgentSpec,
    MemoryConfig,
    is_openai_model_id,
)
from app.services import (
    agent_iam,
    context_layer_gateway,
    cost_tags,
    inference_profiles,
    project_gateway,
    project_memory,
    project_telemetry,
    registry_console,
    skill_paths,
)
from app.services import kb_gateway as kbgw
from app.services.agentcore import harness as hc
from app.services.agentcore.client import control_client
from app.services.memory import memory_arn_for
from app.services.workspace import WorkspaceContext
from app.templates import agent_context_support, context_layer_support

logger = logging.getLogger("launchpad.deploy")

BUILTIN_TOOL_TYPES = {
    "code-interpreter": "agentcore_code_interpreter",
    "browser": "agentcore_browser",
}
GATEWAY_SCOPE = "launchpad-gw/invoke"
_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")

# spec.model_source → HarnessBedrockModelConfig.apiFormat. Both sources ride the
# same bedrockModelConfig union branch: Mantle-hosted models speak the Responses
# API, native Bedrock models the Converse API, and the harness execution role
# authenticates either — the keyed branches (openAiModelConfig / geminiModelConfig
# / liteLlmModelConfig) would demand an AgentCore Identity API-key credential
# provider ARN this repo never provisions. A dict, not a branch, so a third
# source is one line.
_API_FORMAT = {"mantle": "responses", "bedrock": "converse_stream"}


def _api_format(spec: AgentSpec) -> str:
    return _API_FORMAT[spec.model_source]


def model_config(spec: AgentSpec) -> dict[str, Any]:
    """``HarnessBedrockModelConfig`` for one spec.

    ``maxTokens`` is the per-model-call output ceiling (not the aggregate
    ``InvokeHarness.maxTokens`` and not ``maxIterations``); it is sent when the spec
    sets one, else ``DEFAULT_GPT_MAX_TOKENS`` for an OpenAI GPT model, else not at all
    (the service default). ``reasoning_effort``
    rides ``additionalParams`` — the managed harness merges that document **verbatim
    into the raw Converse request kwargs** (it is not a Strands ``BedrockModel`` config
    block, so the snake_case ``additional_request_fields`` key is rejected by botocore
    as an unknown parameter — observed live on a real InvokeHarness). The key must
    therefore be the AWS wire name ``additionalModelRequestFields``, under which
    OpenAI GPT-5.x / GPT-6 on Bedrock accepts ``{"reasoning": {"effort": …}}`` (a flat
    ``reasoning_effort`` is likewise rejected). ``AgentSpec`` already refuses the knob
    for any other model/source pairing, so this function never has to guess a second
    shape.
    """
    config: dict[str, Any] = {"modelId": spec.model_id, "apiFormat": _api_format(spec)}
    max_tokens = spec.max_tokens
    if max_tokens is None and is_openai_model_id(spec.model_id):
        max_tokens = DEFAULT_GPT_MAX_TOKENS
    if max_tokens is not None:
        config["maxTokens"] = max_tokens
    if spec.reasoning_effort is not None:
        config["additionalParams"] = {
            "additionalModelRequestFields": {"reasoning": {"effort": spec.reasoning_effort}}
        }
    return config


def _kb_prompt(spec: AgentSpec) -> str:
    """System-prompt section mapping mounted KBs to their gateway tool names.

    Deliberately not shared with ``app.templates.kb_support.kb_prompt_section``:
    that one names the ``kb_search`` tool the zip/container templates generate,
    this one names the kb-gw MCP tools only a harness can reach.
    """
    agentic = kbgw.agentic_target_name(spec.name)
    lines = [
        "",
        "## Knowledge bases",
        f"Retrieval tools are mounted for you. Prefer `{agentic}___AgenticRetrieveStream`",
        "(multi-step retrieval across every mounted knowledge base, returns a cited",
        "answer) for open questions; use a per-KB `…___Retrieve` tool for a targeted",
        "single search. Mounted knowledge bases:",
    ]
    for kb in spec.knowledge_bases:
        label = kb.name or kb.kb_id
        target = kbgw.retrieve_target_name(kb.kb_id, kb.name or kb.kb_id)
        desc = f" — {kb.description}" if kb.description else ""
        lines.append(f"- {label} (tool `{target}___Retrieve`){desc}")
    lines.append(_KB_END)
    return "\n".join(lines)


_KB_MARKER = "\n## Knowledge bases\nRetrieval tools are mounted for you."
# The console opens a cited S3 source through `GET /api/knowledge-bases/source`, so a
# source must stay a Markdown link — the title reads, the URI is only the target.
_KB_END = (
    "Ground answers on retrieved content and cite each source you use as a Markdown "
    "link: the document title as the text, the result's source URI as the target; "
    "never paste a bare URI."
)
# the closing line Harnesses deployed before that change still carry
_KB_END_LEGACY = "Ground answers on retrieved content and cite sources when you use them."


def _context_prompt(spec: AgentSpec) -> str:
    """The COA context-layer section (namespace + tool guidance), or ''.

    Direct: the COA tool itself is never deployed, it rides each console turn's tools
    override with the member's token (``services/invoke.harness_turn_overrides``), and
    the model sees ``coa_<tool>``. Gateway mode: the managed gateway is deployed as the
    attachment ``launchpad_coa_gw`` (``_build_live_params``), swapped each turn for a
    ``remote_mcp`` server with the member's JWT, and the model sees
    ``launchpad_coa_gw_coa___<tool>``."""
    return context_layer_support.addendum_for(
        spec, tool_prefix=context_layer_support.harness_tool_prefix(spec)
    )


# every addendum a Harness may have been deployed with (the access mode can change
# between a deploy and a prompt read back from it)
_CONTEXT_PREFIXES = (
    context_layer_support.HARNESS_TOOL_PREFIX,
    context_layer_support.GATEWAY_TOOL_PREFIX,
)


def strip_generated_prompt(spec: AgentSpec, text: str) -> str:
    """Remove the platform-appended KB, mount and COA context-layer sections from a
    prompt read back from AWS.

    The deployed ``systemPrompt`` is ``spec.system_prompt + _kb_prompt(spec) +
    mounts.prompt_note(spec)`` (+ the COA context-layer section), so a prompt revised
    from the LIVE Harness (an AI recommendation) carries those sections too; storing
    it as the spec prompt would make the next deploy append them twice (measured live
    2026-09-30). Exact block first; otherwise (KB only) the marker through the
    section's closing line, in case the revision reflowed the KB bullet lines.
    Every COA addendum the Harness may carry (direct or gateway mode) is stripped."""
    for prefix in _CONTEXT_PREFIXES:
        context = context_layer_support.addendum_for(spec, tool_prefix=prefix)
        if context and context in text:
            text = text.replace(context, "").rstrip()
    agent_context = agent_context_support.prompt_addendum(spec, "harness")
    if agent_context and agent_context in text:
        text = text.replace(agent_context, "").rstrip()
    note = mounts.prompt_note(spec)
    if note and note in text:
        text = text.replace(note, "").rstrip()
    if not spec.knowledge_bases:
        return text
    block = _kb_prompt(spec)
    if block in text:
        return text.replace(block, "").rstrip()
    start = text.find(_KB_MARKER)
    if start < 0:
        return text
    for closing in (_KB_END, _KB_END_LEGACY):
        end = text.find(closing, start)
        if end >= 0:
            tail = text[end + len(closing):]
            break
    else:
        tail = ""
    return (text[:start] + tail).rstrip()


def build_create_params(
    spec: AgentSpec,
    execution_role_arn: str,
    memory_arn: str | None,
    gateway: dict[str, str] | None = None,
    kb_gateway: dict[str, str] | None = None,
    gateway_attachments: list[dict[str, Any]] | None = None,
    shared_gateway_arn: str | None = None,
    vpc: dict[str, list[str]] | None = None,
    region: str | None = None,
) -> dict:
    """AgentSpec → CreateHarness kwargs. Harness names disallow hyphens.

    ``gateway`` carries {arn, oauth_provider_arn[, scopes]} — any spec tool of type
    "gateway" attaches the shared gateway with CLIENT_CREDENTIALS outbound auth
    (legacy config-less ToolRefs). ``gateway_attachments`` is the server-side
    live Registry/Gateway resolution for new ToolRefs and takes precedence.
    ``kb_gateway`` carries the same shape for launchpad-kb-gw; it attaches when
    the spec mounts knowledge bases. ``shared_gateway_arn`` names the workspace's
    shared launchpad-gw: a Registry record on it is one Gateway *target*, so the
    derived ``allowedTools`` selects only that record's tools, never the others'.
    """
    system_prompt = spec.system_prompt
    if spec.knowledge_bases:
        system_prompt += _kb_prompt(spec)
    # the BYO mounts the agent can use (storage-mounts §3.2)
    system_prompt += mounts.prompt_note(spec)
    system_prompt += _context_prompt(spec)
    # the bound Agent Context's id + tool guidance (agent_context_support)
    system_prompt += agent_context_support.prompt_addendum(spec, "harness")
    params: dict[str, Any] = {
        "harnessName": spec.name.replace("-", "_"),
        "executionRoleArn": execution_role_arn,
        "model": {"bedrockModelConfig": model_config(spec)},
        "systemPrompt": [{"text": system_prompt}],
        "maxIterations": spec.max_iterations,
        "timeoutSeconds": spec.timeout_seconds,
    }
    tools = []
    # Names of the tools that reach launchpad-kb-gw — when the spec restricts
    # allowedTools, the mounted retrieval tools must be allowed too or the KB
    # section in the prompt names tools the model can never call.
    kb_tool_names: list[str] = []
    # configured Gateway alias → (the spec's gateway refs it serves, is it the shared
    # launchpad-gw) — the input of the target-scoped allowedTools below
    gateway_scopes: dict[str, tuple[list[dict[str, Any]], bool]] = {}
    gateway_refs = [t.model_dump() for t in spec.tools if t.type == "gateway"]
    for tool in spec.tools:
        if tool.type == "builtin" and tool.name in BUILTIN_TOOL_TYPES:
            tools.append({"type": BUILTIN_TOOL_TYPES[tool.name], "name": tool.name})
        elif tool.type == "mcp" and tool.config.get("url"):
            # External remote MCP server (streamable-http), typically picked
            # from an APPROVED registry MCP record. Unauthenticated for now —
            # header/Identity-based auth is a follow-up.
            tools.append(
                {
                    "type": "remote_mcp",
                    "name": tool.name,
                    "config": {"remoteMcp": {"url": tool.config["url"]}},
                }
            )
    if gateway_attachments is not None:
        used_names: set[str] = set()
        for index, attachment in enumerate(gateway_attachments, start=1):
            gateway_arn = attachment.get("gateway_arn")
            outbound_auth = attachment.get("outbound_auth")
            if not gateway_arn or not outbound_auth:
                raise ValueError("resolved Gateway attachment is missing ARN or outbound auth")
            name = _gateway_tool_name(
                str(attachment.get("gateway_name") or "gateway"),
                index,
                used_names,
            )
            tools.append(
                {
                    "type": "agentcore_gateway",
                    "name": name,
                    "config": {
                        "agentCoreGateway": {
                            "gatewayArn": gateway_arn,
                            "outboundAuth": outbound_auth,
                        }
                    },
                }
            )
            if kb_gateway and gateway_arn == kb_gateway["arn"]:
                kb_tool_names.append(name)
            shared = bool(shared_gateway_arn) and gateway_arn == shared_gateway_arn
            served = [
                ref for ref in gateway_refs
                if (ref["config"].get("gateway_id") == attachment.get("gateway_id")
                    if ref["config"].get("gateway_id") else shared)
            ]
            if served:
                gateway_scopes[name] = (served, shared)
    elif gateway and any(t.type == "gateway" for t in spec.tools):
        gateway_scopes["launchpad_gw"] = (gateway_refs, True)
        tools.append(
            {
                "type": "agentcore_gateway",
                "name": "launchpad_gw",
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": gateway["arn"],
                        "outboundAuth": {
                            "oauth": {
                                "providerArn": gateway["oauth_provider_arn"],
                                "grantType": "CLIENT_CREDENTIALS",
                                "scopes": list(gateway.get("scopes") or [GATEWAY_SCOPE]),
                            }
                        },
                    }
                },
            }
        )
    resolved_gateway_arns = {
        attachment.get("gateway_arn")
        for attachment in gateway_attachments or []
    }
    if (
        kb_gateway
        and spec.knowledge_bases
        and kb_gateway["arn"] not in resolved_gateway_arns
    ):
        kb_tool_names.append("launchpad_kb_gw")
        tools.append(
            {
                "type": "agentcore_gateway",
                "name": "launchpad_kb_gw",
                "config": {
                    "agentCoreGateway": {
                        "gatewayArn": kb_gateway["arn"],
                        "outboundAuth": {
                            "oauth": {
                                "providerArn": kb_gateway["oauth_provider_arn"],
                                "grantType": "CLIENT_CREDENTIALS",
                                "scopes": list(kb_gateway.get("scopes") or [GATEWAY_SCOPE]),
                            }
                        },
                    }
                },
            }
        )
    if spec.agent_context is not None:
        # Both the direct MCP server and the scoped Gateway live in this workspace.
        if not region:
            raise ValueError("binding an Agent Context needs the workspace region")
        tools.append(agent_context_support.harness_tool(region, spec))
    if tools:
        params["tools"] = tools
    if spec.skills:
        params["skills"] = [_skill_source(path) for path in spec.skills]
    if spec.allowed_tools is None:
        allowed = []
        for pattern in selected_tool_patterns(tools, bool(spec.skills), spec.native_tools):
            scope = gateway_scopes.get(pattern.removeprefix("@"))
            if pattern == f"@{agent_context_support.SERVER_NAME}" and spec.agent_context:
                # only the opened AWS Context tools, never the server's write tools
                allowed.extend(agent_context_support.harness_selectors(spec))
                continue
            allowed.extend(
                gateway_target_selectors(pattern.removeprefix("@"), scope[0], shared=scope[1])
                if scope else [pattern]
            )
        allowed = list(dict.fromkeys(allowed))
    else:
        # Restricts LLM tool selection only (InvokeHarness); IAM is unaffected, which is
        # why the per-agent role stays the real boundary (services/agent_iam.py). A
        # mounted KB's gateway tool is added as ``@<tool name>`` (the service model's
        # ``@server`` pattern) — only when KBs are actually mounted, never ``*``.
        allowed = list(spec.allowed_tools)
        for name in kb_tool_names:
            if spec.knowledge_bases and f"@{name}" not in allowed:
                allowed.append(f"@{name}")
        # gateway mode: the managed COA gateway is the context layer, never filtered out
        # by an explicit list (the direct path appends ``@coa`` per turn the same way)
        if spec.agent_context is not None:
            allowed.extend(sel for sel in agent_context_support.harness_selectors(spec)
                           if sel not in allowed)
        selector = context_layer_support.GATEWAY_SELECTOR
        if (
            context_layer_support.via_gateway(spec)
            and any(t["name"] == context_layer_support.GATEWAY_ALIAS for t in tools)
            and selector not in allowed
        ):
            allowed.append(selector)
    params["allowedTools"] = allowed
    environment_variables = mounts.with_mounts_env(dict(spec.env), spec)
    if environment_variables:
        params["environmentVariables"] = environment_variables
    # session storage + S3 Files / EFS mounts on the backing runtime (storage-mounts
    # §3.2) and, for a VPC agent, its network (``vpc`` = the resolved profile, design
    # §12.6; BYO mounts require one); omitted on create means none / PUBLIC.
    # Re-publish merges this with GetHarness (`hc.environment_for_update`).
    environment = hc.environment_for_create(filesystem_configurations(spec), vpc)
    if environment:
        params["environment"] = environment
    if (spec.memory.short_term or spec.memory.long_term) and memory_arn:
        params["memory"] = {"agentCoreMemoryConfiguration": {"arn": memory_arn}}
    elif not (spec.memory.short_term or spec.memory.long_term):
        # Explicit opt-out. Omitting ``memory`` on CreateHarness is NOT "no memory":
        # the service model documents the default as harness-managed memory with the
        # SEMANTIC + SUMMARIZATION long-term strategies. ``wrap_params_for_update``
        # already sends this variant for a flag-less spec; create now agrees.
        params["memory"] = {"disabled": {}}
    return params


def _gateway_tool_name(name: str, index: int, used: set[str]) -> str:
    base = _TOOL_NAME_RE.sub("_", name).strip("_") or f"gateway_{index}"
    if base[0].isdigit():
        base = f"gateway_{base}"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _skill_source(path: str) -> dict[str, Any]:
    """spec.skills entry → HarnessSkills member. The API's ``path`` member is a
    *filesystem* path — S3 URIs sent there pass validation but are silently
    never loaded at runtime; S3 sources belong in {"s3": {"uri": <dir prefix>}}.
    Legacy specs may carry `…/SKILL.md` file paths — normalize to the directory."""
    if path.startswith("s3://"):
        return {"s3": {"uri": path.removesuffix("SKILL.md")}}
    return {"path": path}


def _kb_gateway_config(resources: dict[str, Any]) -> dict[str, Any] | None:
    """{arn, oauth_provider_arn, scopes} of launchpad-kb-gw from an agent's
    (`project_gateway.effective_resources`) resource map."""
    if resources.get("kb_gateway_arn") and resources.get("oauth_provider_arn"):
        return {
            "arn": resources["kb_gateway_arn"],
            "oauth_provider_arn": resources["oauth_provider_arn"],
            "scopes": project_gateway.gateway_scopes(resources),
        }
    return None


def _pinned_params(
    spec: AgentSpec, workspace: WorkspaceContext, pin: dict[str, Any]
) -> dict[str, Any]:
    """CreateHarness kwargs from an assistant approval's REVIEWED bindings.

    Nothing is re-resolved: the gateway ARNs + outbound-auth identities, the memory
    ARN and the KB gateway come from ``pin["bindings"]["resources"]`` exactly as the
    member approved them (the job-entry guard and the stages verify the live
    resources still match before any write). ``executionRoleArn`` is still the
    provision stage's own product.
    """
    res = (pin.get("bindings") or {}).get("resources") or {}
    attachments = [
        {
            "gateway_id": gateway_id,
            "gateway_arn": g.get("gateway_arn"),
            "gateway_name": g.get("gateway_name") or gateway_id,
            "outbound_auth": g.get("outbound_auth"),
        }
        for gateway_id, g in (res.get("gateways") or {}).items()
    ]
    memory = res.get("memory") or {}
    kb = res.get("kb_gateway") or None
    kb_gateway = (
        {"arn": kb["gateway_arn"], "oauth_provider_arn": kb["oauth_provider_arn"],
         "scopes": list(kb.get("scopes") or [GATEWAY_SCOPE])}
        if kb and kb.get("gateway_arn") and kb.get("oauth_provider_arn")
        else None
    )
    if spec.knowledge_bases and kb_gateway:
        # the KB gateway rides as a pinned attachment too, so build_create_params
        # never consults the (possibly drifted) workspace resource map for it
        attachments.append({
            "gateway_arn": kb_gateway["arn"],
            "gateway_name": "launchpad_kb_gw",
            "outbound_auth": {"oauth": {"providerArn": kb_gateway["oauth_provider_arn"],
                                        "grantType": "CLIENT_CREDENTIALS",
                                        "scopes": kb_gateway["scopes"]}},
        })
    return build_create_params(
        spec,
        workspace.resources.get("execution_role_arn", ""),
        memory.get("arn") if memory.get("mode") == "workspace" else None,
        kb_gateway=kb_gateway,
        gateway_attachments=attachments,
        shared_gateway_arn=workspace.resources.get("gateway_arn"),
        vpc=spec_vpc(spec, workspace.id),
        region=workspace.region,
    )


def _verify_pinned_resources(
    ctx: StageContext, spec: AgentSpec, pin: dict[str, Any], *, skills: bool
) -> None:
    """Fail closed right before a write when a reviewed resource drifted: live gateway
    auth vs pinned, live skill content digest vs pinned."""
    from app.assistant.service import skill_content_snapshot

    res = (pin.get("bindings") or {}).get("resources") or {}
    pinned_gateways = res.get("gateways") or {}
    if pinned_gateways:
        live = {
            a.get("gateway_id"): a
            for a in registry_console.resolve_gateway_attachments(spec.tools, ctx.workspace)
        }
        for gateway_id, pinned in pinned_gateways.items():
            current = live.get(gateway_id)
            if (
                current is None
                or current.get("gateway_arn") != pinned.get("gateway_arn")
                or current.get("outbound_auth") != pinned.get("outbound_auth")
            ):
                raise RuntimeError(
                    f"gateway {gateway_id}: live ARN/outbound auth differ from the reviewed "
                    "bindings — refusing to deploy a resolution the member did not approve"
                )
    if skills:
        from app.assistant.service import verify_skill_copy

        copies = pin.get("skill_copies") or {}
        for key, pinned in (res.get("skills") or {}).items():
            copy_uri = copies.get(pinned["path"])
            if copy_uri:
                verify_skill_copy(ctx.workspace, copy_uri, pinned)  # the bytes the request loads
                continue
            snapshot = skill_content_snapshot(ctx.workspace, pinned["path"])
            if snapshot is None or snapshot["content_digest"] != pinned.get("content_digest"):
                raise RuntimeError(
                    f"skill '{key}': the bundle at {pinned['path']} no longer matches the "
                    "reviewed content — refusing to deploy changed skill bytes"
                )


def _build_live_params(
    spec: AgentSpec, workspace: WorkspaceContext, pin: dict[str, Any] | None = None
) -> dict[str, Any]:
    if pin:
        return _pinned_params(spec, workspace, pin)
    # the deploy runs as the agent's project: an isolated, provisioned project's
    # gateway tokens come from its own provider and scopes (§10.6) and its default
    # memory is its own (§10.4); every other project reads the workspace map as is
    resources = project_gateway.effective_resources(
        workspace.resources, current_project(), workspace.id)
    # a spec-pinned memory overrides the project's / workspace's default memory
    memory_arn = (
        memory_arn_for(workspace, spec.memory.memory_id)
        if spec.memory.memory_id
        else project_memory.memory_resources(resources, workspace.id).get("memory_arn")
    )
    # gateway mode: 409 context_layer.gateway_unavailable without the managed gateway,
    # before any Registry read
    managed = (
        context_layer_gateway.require_harness_attachment(workspace)
        if context_layer_support.via_gateway(spec)
        else None
    )
    attachments = registry_console.resolve_gateway_attachments(spec.tools, workspace)
    if managed is not None:
        # first, so it claims the alias the prompt addendum names (``_gateway_tool_name``
        # suffixes a later duplicate); a Registry attachment of the same gateway is
        # dropped, as resolve_gateway_attachments keeps one attachment per ARN
        attachments = [
            managed,
            *(a for a in attachments if a.get("gateway_arn") != managed["gateway_arn"]),
        ]
    return build_create_params(
        spec,
        resources.get("execution_role_arn", ""),
        memory_arn,
        kb_gateway=_kb_gateway_config(resources),
        gateway_attachments=attachments,
        shared_gateway_arn=resources.get("gateway_arn"),
        vpc=spec_vpc(spec, workspace.id),
        region=workspace.region,
    )


def client_token(deployment_id: str) -> str:
    """CreateHarness/UpdateHarness ``clientToken`` for one deployment run.

    Derived from the persisted Deployment id — not from scratch state — so a job
    resumed after a crash between the AWS call and the ledger write repeats the
    *same* request instead of creating a second harness. Model constraints
    (2023-06-05): 33–256 chars, ``[a-zA-Z0-9](-*[a-zA-Z0-9]){0,256}``.
    """
    return f"lp-{deployment_id}"


def _execution_role_arn(ctx: StageContext, agent: Agent) -> str:
    """The role the harness request must carry.

    The provision stage's result is preferred; a resumed job whose scratch was lost
    re-derives the deterministic per-agent role name (`agent_iam.role_name_for`)
    instead of silently falling back to the shared workspace role. System presets
    fail closed: they are never created or updated on the shared role.
    """
    arn = ctx.scratch.get("execution_role_arn")
    if not arn:
        if get_settings().per_agent_execution_roles:
            arn = (
                f"arn:{ctx.workspace.partition}:iam::{ctx.workspace.account_id}:role/"
                f"{agent_iam.role_name_for(agent.name, agent.id)}"
            )
        else:
            arn = agent_iam.shared_role_arn(ctx.workspace)
    if agent.system_key:
        from app.system_agents.service import require_dedicated_role

        require_dedicated_role(agent, arn, ctx.workspace, get_settings())
    return arn


def _attribute_to_project(
    ctx: StageContext, agent: Agent, params: dict[str, Any]
) -> dict[str, Any]:
    """Every harness carries the unified cost tags (cost-tags design §1.1: its
    project — `shared` for a system preset —, workspace, agent id, department and the
    project's own cost tags). Projects design §10.8 adds, for an isolated project's
    harness only, the span resource attributes on its environment variables and —
    behind `project_inference_profiles`, Bedrock-hosted models only — the project's
    application inference profile as the model id."""
    out = dict(params)
    out["tags"] = cost_tags.agent_tags(agent, ctx.workspace.id)
    if not project_telemetry.attributed(agent.project_id):
        return out
    environment = project_telemetry.with_project_attributes(
        out.get("environmentVariables") or {}, project_id=agent.project_id,
        agent_id=agent.id, workspace_id=ctx.workspace.id,
    )
    out["environmentVariables"] = environment
    out["tags"] = {**out["tags"], **project_telemetry.tags_from_environment(environment)}
    spec = AgentSpec(**agent.spec)
    if spec.model_source == "bedrock" and inference_profiles.enabled():
        db = ctx.session()
        try:
            model_id = inference_profiles.model_id_for(
                db, project_id=agent.project_id, workspace=ctx.workspace,
                model_id=spec.model_id, log=ctx.log,
            )
        finally:
            db.close()
        if model_id != spec.model_id:
            model = dict(out["model"])
            model["bedrockModelConfig"] = {**model["bedrockModelConfig"], "modelId": model_id}
            out["model"] = model
            ctx.log(f"model {spec.model_id} via the project's inference profile {model_id}")
    return out


def _dedicated_memory_preset(agent: Agent) -> bool:
    key = getattr(agent, "system_key", None)
    if not key:
        return False
    from app.system_agents.presets import get_preset

    preset = get_preset(key)
    return bool(preset and preset.dedicated_memory)


def _with_dedicated_memory(agent: Agent, spec: AgentSpec, workspace: WorkspaceContext) -> AgentSpec:
    """The spec as this deploy builds the harness and its role from it.

    A preset with a dedicated Memory (the Greenlight steward) stores only the intent
    (``memory.short_term``): the Memory is the workspace's own, found in its resource
    map once the provision stage has ensured it. With it, the harness gets that Memory
    and the role a grant scoped to exactly it; without it (it could not be created) the
    harness is built with memory explicitly disabled — never the service's managed
    default — and the steward still works, only without resuming a reclaimed session."""
    key = getattr(agent, "system_key", None)
    if not key:
        return spec
    from app.greenlight_steward import memory as steward_memory
    from app.system_agents.presets import get_preset

    preset = get_preset(key)
    if preset is None or not preset.dedicated_memory:
        return spec
    found = steward_memory.memory_of(workspace)
    memory = (
        MemoryConfig(short_term=True, long_term=False, memory_id=found[0]) if found
        else MemoryConfig(short_term=False, long_term=False, memory_id=None)
    )
    return spec.model_copy(update={"memory": memory})


def _stage_generate(ctx: StageContext, agent: Agent) -> StageResult:
    spec = _with_dedicated_memory(agent, AgentSpec(**agent.spec), ctx.workspace)
    if agent.system_key:
        from app.system_agents.service import require_dedicated_role

        # Fail closed before any AWS call: a preset never rides the shared role.
        require_dedicated_role(agent, None, ctx.workspace, get_settings())
    pin = ctx.scratch.get("assistant_pin")
    if pin:
        _verify_pinned_resources(ctx, spec, pin, skills=True)
    params = _attribute_to_project(ctx, agent, _build_live_params(spec, ctx.workspace, pin))
    ctx.scratch["create_params"] = params
    ctx.log(
        f"harness request generated for {params['harnessName']} · "
        f"model {spec.model_id} ({spec.model_source} · {_api_format(spec)})"
    )
    return StageResult(detail=f"harnessName: {params['harnessName']}")


def _package_assistant_skills(ctx: StageContext, agent: Agent, pin: dict[str, Any]) -> StageResult:
    """Approved assistant job: prove the reviewed skill bytes, publish them as an
    immutable content-addressed copy in the workspace's artifacts bucket, and switch
    the agent's spec + the job pin to the COPY URIs (so IAM, the request and every
    later resume use the copy). Idempotent: an existing copy with identical bytes is
    reused; different bytes under the same digest are refused."""
    from app.assistant.service import publish_skill_copy
    from app.models.ledger import Job

    spec = AgentSpec(**agent.spec)
    pinned_skills = ((pin.get("bindings") or {}).get("resources") or {}).get("skills") or {}
    if not spec.skills:
        return StageResult(skipped=True, detail="skipped · harness — no skills to pin")
    copies: dict[str, str] = dict(pin.get("skill_copies") or {})
    by_path = {v["path"]: v for v in pinned_skills.values()}
    for path in (pin.get("bindings") or {}).get("skills") or []:
        pinned = by_path.get(path)
        if pinned is None or not pinned.get("source_prefix") or not pinned.get("content_digest"):
            raise RuntimeError(f"skill {path}: no reviewed byte identity to pin — refusing")
        if path not in copies:
            copies[path] = publish_skill_copy(ctx.workspace, pinned)
            ctx.log(f"skill {path} → immutable copy {copies[path]}")
    db = ctx.session()
    try:
        row = db.get(Agent, agent.id)
        job = db.get(Job, ctx.job_id)
        new_spec = dict(row.spec)
        pinned_paths = (pin.get("bindings") or {}).get("skills") or []
        new_spec["skills"] = [copies.get(p, p) for p in pinned_paths]
        row.spec = new_spec
        bucket = ctx.workspace.resources.get("artifacts_bucket")
        skill_paths.remember(
            db, ctx.workspace.id, row.project_id,
            [skill_paths.parse(uri, bucket).prefix for uri in copies.values()], COPY)
        payload = dict(job.payload)
        payload["assistant"] = {**payload["assistant"], "skill_copies": copies}
        job.payload = payload
        db.commit()
        agent.spec = new_spec
    finally:
        db.close()
    pin["skill_copies"] = copies
    ctx.scratch["create_params"] = _build_live_params(AgentSpec(**agent.spec), ctx.workspace, pin)
    return StageResult(detail=f"{len(copies)} reviewed skill bundle(s) pinned as immutable copies")


def _stage_package(ctx: StageContext, agent: Agent) -> StageResult:
    pin = ctx.scratch.get("assistant_pin")
    if pin:
        return _package_assistant_skills(ctx, agent, pin)
    if agent.system_key:
        # A system-managed preset's only artifact is its versioned skill bundle. The
        # upload happens here — inside the job, with stage status — never on a read.
        from app.system_agents.service import package_preset_skills

        return package_preset_skills(ctx, agent)
    return StageResult(skipped=True, detail="skipped · harness — no build required")


def _stage_provision(ctx: StageContext, agent: Agent, iam_client: Any = None) -> StageResult:
    spec = AgentSpec(**agent.spec)
    if _dedicated_memory_preset(agent):
        # before the role: its memory grant is scoped to this Memory. A Memory that cannot
        # be had leaves the harness memory-disabled (``_with_dedicated_memory``)
        from app.greenlight_steward import memory as steward_memory

        steward_memory.ensure(ctx.workspace, control_client(ctx.workspace), ctx.log)
        spec = _with_dedicated_memory(agent, spec, ctx.workspace)
        ctx.scratch["create_params"] = _attribute_to_project(
            ctx, agent, _build_live_params(spec, ctx.workspace, ctx.scratch.get("assistant_pin")))
    pin = ctx.scratch.get("assistant_pin")
    reviewed_gw: dict[str, str] | None = None
    if pin and spec.knowledge_bases:
        # Assistant approval: the EXISTING, READY gateway the member reviewed (id, ARN,
        # URL, inbound authorizer type + configuration) is verified FIRST — before the
        # execution role or any target is created or changed. Never list-and-create.
        expected = ((pin.get("bindings") or {}).get("resources") or {}).get("kb_gateway") or {}
        reviewed_gw = kbgw.lookup_existing_kb_gateway(
            control_client(ctx.workspace), ctx.workspace, expected=expected
        )
        ctx.log(f"kb gateway {reviewed_gw['id']} verified READY (existing, reviewed)")
    role_arn, role_detail = agent_iam.provision_execution_role(
        agent, spec, get_settings(), ctx.workspace, ctx.log, iam=iam_client
    )
    ctx.scratch["execution_role_arn"] = role_arn

    if spec.knowledge_bases:
        if agent.system_key:
            from app.system_agents.service import verify_knowledge_bases

            # The install body was only shape-validated; prove the KBs exist in THIS
            # workspace before any gateway target is created for them.
            verify_knowledge_bases(ctx, spec)
        control = control_client(ctx.workspace)
        if reviewed_gw is not None:
            gw = reviewed_gw  # verified above, before the IAM writes
        else:
            gw = kbgw.ensure_kb_gateway_persisted(control, ctx.workspace)
        for kb in spec.knowledge_bases:
            kbgw.ensure_retrieve_target(
                control, gw["id"], kb.kb_id, kb.name or kb.kb_id, kb.description
            )
        kbgw.sync_agentic_target(
            control,
            gw["id"],
            spec.name,
            [
                {"kb_id": kb.kb_id, "description": kb.description or kb.name}
                for kb in spec.knowledge_bases
            ],
        )
        # generate ran before the KB gateway existed on first attach — rebuild
        # the request now that kb_gateway_* resources are persisted
        ctx.scratch["create_params"] = _build_live_params(spec, ctx.workspace, pin)
        ctx.log(f"kb gateway ready · {len(spec.knowledge_bases)} knowledge base(s) mounted")
        return StageResult(
            detail=f"{role_detail} · kb targets ready ({len(spec.knowledge_bases)})"
        )

    # re-publish with every KB unselected → drop the stale per-agent target
    resources = ctx.workspace.resources
    if resources.get("kb_gateway_id"):
        kbgw.sync_agentic_target(
            control_client(ctx.workspace), resources["kb_gateway_id"], spec.name, []
        )
    return StageResult(detail=role_detail)


def _update_network(ctx: StageContext, spec: AgentSpec, workspace_id: str | None) -> Any:
    """The network an UpdateHarness sends (design §12.6): the spec's profile when it
    names one; PUBLIC when this re-publish moved the agent off its profile (the job
    carries the old network); otherwise the live value is kept, so a harness whose
    network was set outside the platform keeps it."""
    vpc = spec_vpc(spec, workspace_id)
    if vpc is not None:
        ctx.log(f"network: {describe_network(vpc)}")
        return vpc
    if ctx.scratch.get(NETWORK_FROM_KEY):
        ctx.log("network: PUBLIC (moved off its network profile)")
        return None
    return hc.KEEP_NETWORK


def _published_mount_paths(db: Any, agent_id: str) -> set[str]:
    return mounts.published_mount_paths(db, agent_id)


def _stage_deploy(ctx: StageContext, agent: Agent) -> StageResult:
    client = control_client(ctx.workspace)
    mode = ctx.scratch.get("mode", "create")
    db = ctx.session()
    try:
        row = db.get(Agent, agent.id)

        pin = ctx.scratch.get("assistant_pin")

        def _params() -> dict[str, Any]:
            params = ctx.scratch.get("create_params")
            if params is None:  # resume/update path without scratch — regenerate
                params = _attribute_to_project(
                    ctx, row, _build_live_params(
                        _with_dedicated_memory(row, AgentSpec(**row.spec), ctx.workspace),
                        ctx.workspace, pin)
                )
            if pin:
                # the last check before the write: the reviewed resources still are
                # what the request is about to send
                _verify_pinned_resources(ctx, AgentSpec(**row.spec), pin, skills=True)
            # generate ran with the workspace's shared role placeholder; the request
            # must carry the role provision actually produced (or re-derived).
            return {
                **params,
                "executionRoleArn": _execution_role_arn(ctx, row),
                "clientToken": client_token(ctx.deployment_id),
            }

        if mode == "update" and row.resource_id:  # in-place re-publish → UpdateHarness
            harness_id = row.resource_id
            update_params = hc.wrap_params_for_update(_params())
            # UpdateHarness takes no tags: the harness is tagged after the update
            tags = update_params.pop("tags", None)
            update_params["harnessId"] = harness_id
            update_params["environment"] = hc.environment_for_update(
                hc.get_harness(client, harness_id),
                filesystem_configurations(AgentSpec(**row.spec)),
                _update_network(ctx, AgentSpec(**row.spec), row.workspace_id),
                managed_paths=_published_mount_paths(db, row.id),
                on_conflict=ctx.log,
            )
            harness = agent_iam.retry_iam_propagation(
                lambda: hc.update_harness(client, update_params), ctx.log
            )
            row.version = str(harness.get("harnessVersion", row.version or "1"))
            db.commit()
            ctx.log(
                f"UpdateHarness accepted · harnessId {harness_id} · new version {row.version}"
            )
            _tag_harness(client, harness.get("arn") or row.arn, tags, ctx.log)
        elif row.resource_id:  # resumed create — harness already made, just poll
            harness_id = row.resource_id
            ctx.log(f"resuming — harness {harness_id} already created, polling status")
        else:  # first create
            create_params = _params()
            harness = hc.create_after_name_release(
                client,
                lambda: agent_iam.retry_iam_propagation(
                    lambda: hc.create_harness(client, create_params), ctx.log
                ),
                create_params["harnessName"],
                ctx.log,
            )
            harness_id = harness["harnessId"]
            row.resource_id = harness_id
            row.arn = harness.get("arn")
            row.version = str(harness.get("harnessVersion", "1"))
            db.commit()
            ctx.log(f"CreateHarness accepted · harnessId {harness_id}")

        ready = hc.wait_harness_ready(client, harness_id, log=ctx.log)
        row.arn = ready["arn"]
        row.version = str(ready.get("harnessVersion", row.version or "1"))
        db.commit()
        ctx.log(f"harness READY · {ready['arn']}")
        return StageResult(detail=f"READY · {ready['arn']}")
    finally:
        db.close()


def _tag_harness(client: Any, arn: str | None, tags: dict[str, str] | None,
                 log: Any) -> None:
    """A re-publish catches up on the harness's cost tags (one created before cost
    tags, or before its project was isolated, has none or old ones). Best-effort: a
    refusal is logged and the deploy goes on (the back-fill reports it)."""
    if not tags or not arn:
        return
    try:
        client.tag_resource(resourceArn=arn, tags=tags)
    except Exception as exc:  # noqa: BLE001 — attribution must not fail a publish
        log(f"tagging {arn} with its project failed: {exc}")


def _stage_register(ctx: StageContext, agent: Agent) -> StageResult:
    from app.deployer.registration import register_stage

    return register_stage(ctx, agent)


STAGES = {
    "generate": _stage_generate,
    "package": _stage_package,
    "provision": _stage_provision,
    "deploy": _stage_deploy,
    "register": _stage_register,
}

register_method("harness", STAGES)


def delete_agent_resources(agent: Agent, workspace: WorkspaceContext) -> None:
    """Remove the AWS-side harness + per-agent KB target for a ledger row (idempotent).

    Raises `AppError("agent.teardown_pending")` when AWS still holds the harness because
    its endpoints are mid-deletion: the caller marks the ledger row deleted anyway and
    `dlc.scheduler.sweep_deleted_resources` finishes the AWS side.
    """
    client = control_client(workspace)
    resources = workspace.resources
    if resources.get("kb_gateway_id"):
        spec_name = (agent.spec or {}).get("name") or agent.name
        try:
            kbgw.delete_agentic_target(client, resources["kb_gateway_id"], spec_name)
        except Exception as exc:  # noqa: BLE001 — target cleanup must not block deletion
            # Deletion still proceeds; log so a leaked launchpad-kb-gw target is findable.
            logger.warning(
                "agent %s: could not delete KB gateway target for '%s' on gateway %s: %s",
                agent.id, spec_name, resources["kb_gateway_id"], f"{type(exc).__name__}: {exc}",
            )
    if not agent.resource_id:
        return
    # a gated agent serves through named endpoints; AgentCore refuses to delete a
    # resource that still has them (Agent-DLC §6)
    from app.dlc.releases import delete_endpoints

    delete_endpoints(agent, client)
    try:
        hc.delete_harness(client, agent.resource_id)
    except client.exceptions.ResourceNotFoundException:
        pass
    except client.exceptions.ConflictException as exc:
        # a harness endpoint can stay DELETING for minutes; do not hold the request
        from app.core.errors import AppError

        raise AppError(
            "agent.teardown_pending",
            "the harness endpoints are still being deleted on AWS; the agent is "
            "removed from the console and the harness is deleted automatically once "
            "AWS lets go",
            {"resource_id": agent.resource_id},
        ) from exc
