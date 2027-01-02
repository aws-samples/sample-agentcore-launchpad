"""Method-aware invoke + undeploy dispatch.

Chat playground (phase 8) and the public API share this single entry point,
so both consumption paths behave identically.
"""

import json
import logging
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, ReadTimeoutError

from app.assistant.sessions import refuse_assistant_session
from app.core.errors import AppError, aws_error_code
from app.core.failure_reason import kept_reason
from app.harness_tool_access import (
    qualify_remote_selectors,
    remap_tool_patterns,
    selected_tool_patterns,
)
from app.models.ledger import Agent
from app.optimization import canary_harness, canary_service
from app.services import answer_rules, guardrail, oauth_sessions, user_gateways
from app.services import inbound_auth as inbound_auth_service
from app.services.agentcore import gateway
from app.services.agentcore import harness as hc
from app.services.agentcore import policy as gateway_api
from app.services.agentcore import runtime as rt
from app.services.agentcore.client import (
    HEARTBEAT_METHODS,
    control_client,
    data_client,
    heartbeat_data_client,
)
from app.services.attachments import PreparedAttachments
from app.services.invoke_session import assert_session_id_compatible
from app.services.model_access import model_access_denied
from app.services.mount_failure import mount_failure
from app.services.runtime_discovery import (
    DISCOVERED_METHOD,
    is_discovered_harness,
    require_invoke_capability,
)
from app.services.workspace import WorkspaceContext, context_for_workspace
from app.templates import agent_context_support, context_layer_support, gateway_support
from app.templates.identity_support import as_user_connections_stored

logger = logging.getLogger(__name__)
BUFFERED_CHUNK_CHARS = 60
# Runtime methods whose generated entrypoint emits the delta/tool/complete
# envelope over SSE (see `rt._runtime_payload_events`). Shared with chat so the
# advertised `mode` and the actual invoke path can't drift apart.
# byoc is included on the strength of the parser's documented fallback: user
# code that answers a JSON {"result": ...} body (BedrockAgentCoreApp's default)
# is folded into one delta, and code that streams SSE streams for real.
NATIVE_STREAM_METHODS = frozenset({"container", "zip_runtime", "byoc"})
# Methods whose agent ARN is an AgentCore *Runtime* — the only resource with a
# session-stop operation. A managed Harness (deployed or imported) has none:
# neither `bedrock-agentcore` nor `bedrock-agentcore-control` models an
# operation that names both Harness and Session.
RUNTIME_SESSION_METHODS = frozenset(
    {"zip_runtime", "studio", "container", "byoc", DISCOVERED_METHOD}
)


def _runtime_user_id(
    agent: Agent,
    actor_id: str,
    runtime_user_id: str | None = None,
) -> str | None:
    """See ``gateway_support.runtime_user_id`` — omitted unless the spec needs it."""
    return gateway_support.runtime_user_id(agent.spec, runtime_user_id or actor_id)


def _pending_force_reauth(agent: Agent, user_id: str | None) -> list[str]:
    """as_user Connections whose revocation is still in force for this user on
    this agent, limited to the spec's own as_user tools. Read per invoke — the
    spec gate keeps it free for every agent without an as_user tool."""
    if not user_id:
        return []
    layered = context_layer_support.attached(agent.spec)
    connections = as_user_connections_stored(agent.spec)
    if not connections and not layered:
        return []
    from app.core.db import SessionLocal

    db = SessionLocal()
    try:
        if layered:
            # the COA tool's Connection is the workspace layer's, not named in the spec
            from app.services import context_layer

            connections = as_user_connections_stored(
                agent.spec, context_layer.connection_for(db, agent.workspace_id)
            )
        if not connections:
            return []
        return oauth_sessions.pending_revocations(
            db,
            agent.workspace_id,
            user_id=user_id,
            agent_id=agent.id,
            providers=connections,
        )
    finally:
        db.close()


def _record_auth_sessions(
    agent: Agent,
    user_id: str | None,
    asks: list[dict[str, Any]],
    *,
    caller_kind: str = oauth_sessions.CALLER_IAM,
    console_user: bool = True,
) -> list[dict[str, Any]]:
    """Persist each forwarded 3LO ask against the user it was asked of, and
    strip the session uri from what goes out to the caller.

    The binding leg (CompleteResourceTokenAuth) needs BOTH the session uri and
    the user id; the user id stays server-side (see services/oauth_sessions.py).
    The browser receives the session uri anyway — the IdP redirect carries it to
    the return page — so only the pairing is worth keeping out of the event.

    An ask raised over the workspace M2M token is refused outright (nothing is
    recorded and no consent URL goes out): its consent would bind to the one
    machine subject every M2M caller shares — see
    ``oauth_sessions.AS_USER_REQUIRES_USER_JWT``.

    ``console_user=False`` (the public /v1 API) refuses every ask the same way:
    the consent is completed by the console's return page for the console user
    the ask was recorded against, and a /v1 caller is an API key whose
    ``actor_id`` names nobody who can sign in — so its session could never
    complete (``oauth_sessions.AS_USER_REQUIRES_CONSOLE``). The vault user a
    /v1 turn presents is its scoped actor (``<agent>__<actor_id>``), never a
    console username, so a consent given in Chat does not carry over either:
    as_user tools are a Chat-console feature, and /v1 says so by name instead
    of handing out a consent URL that dead-ends.
    """
    if not asks:
        return asks
    if not console_user:
        first = asks[0]
        raise oauth_sessions.as_user_requires_console(
            provider=str(first.get("provider") or ""),
            tool=str(first.get("tool") or ""),
            agent_id=agent.id,
        )
    if caller_kind == oauth_sessions.CALLER_M2M:
        first = asks[0]
        raise oauth_sessions.as_user_requires_user_jwt(
            provider=str(first.get("provider") or ""),
            tool=str(first.get("tool") or ""),
            agent_id=agent.id,
        )
    from app.core.db import SessionLocal

    out: list[dict[str, Any]] = []
    db = SessionLocal()
    try:
        for ask in asks:
            session_uri = str(ask.get("session_uri") or "")
            if session_uri and user_id:
                oauth_sessions.record_pending(
                    db,
                    agent.workspace_id,
                    session_uri=session_uri,
                    provider=str(ask.get("provider") or ""),
                    user_id=user_id,
                    agent_id=agent.id,
                    tool=str(ask.get("tool") or ""),
                    scopes=ask.get("scopes") or (),
                    caller_kind=caller_kind,
                )
            public = {k: v for k, v in ask.items() if k != "session_uri"}
            out.append({**public, "agent_id": agent.id})
    finally:
        db.close()
    return out


TOOL_APPROVAL_REQUIRES_CONSOLE = "agent.tool_approval_requires_console"

# The console chat turn's approvals (strands-builder SB-2 tool hooks), set by
# ``routers/chat.py`` in the turn's worker context: the chat stream between the two
# (``services/chat.chat_stream``) carries no approvals of its own. Read only for a
# console caller that passed none explicitly, so /v1 and evaluations never send it.
CONSOLE_TOOL_APPROVALS: ContextVar[dict[str, Any] | None] = ContextVar(
    "launchpad_console_tool_approvals", default=None,
)


def console_tool_approvals(approved: list[str] | None) -> dict[str, Any]:
    """The payload a console chat turn sends: the caller can approve, and the tools
    the user approved on the card for this turn (one entry = one call)."""
    return {"interactive": True, "approved": [str(n) for n in approved or [] if n]}


def _turn_approvals(
    tool_approvals: dict[str, Any] | None, console_user: bool
) -> dict[str, Any] | None:
    if not console_user:
        return None
    return tool_approvals if tool_approvals is not None else CONSOLE_TOOL_APPROVALS.get()


def delegated_user_for(agent: Agent, user: str | None, console_user: bool) -> str | None:
    """The console username the platform authenticated, for an agent that calls
    other agents (Agent tools or Delegation): its call core names a Specialist's
    ``runtimeUserId`` (Identity vault slot) from it. A caller with no signed-in
    console user (``/v1``, evaluations, channels) never sends one, and every other
    agent's payload is unchanged."""
    if not user or not console_user:
        return None
    spec = agent.spec or {}
    if spec.get("agent_tools") or spec.get("delegation") is not None:
        return user
    return None


def tool_approval_requires_console(*, tool: str = "", agent_id: str = "") -> AppError:
    """The named refusal for an approval-list tool (strands-builder SB-2 tool hooks)
    the agent tried on a /v1 turn — only a person in the console chat can approve
    it, the same reasoning as ``oauth_sessions.as_user_requires_console``."""
    return AppError(
        TOOL_APPROVAL_REQUIRES_CONSOLE,
        f"tool {tool!r} needs a person's approval in the Launchpad console chat; it "
        "cannot run through /v1",
        {"tool": tool, "agent_id": agent_id},
        status_code=409,
    )


def upstream_invoke_error(exc: BaseException, *, public: bool = False) -> AppError | None:
    """The named 502 for an invoke that died upstream of the platform — the model or
    the runtime failed mid-answer (a streamed ``internalServerException`` /
    ``runtimeClientError``, a 5xx, a dropped stream), the failures
    ``transient_invoke_error`` already replays for an evaluation run. Without it the
    HTTP routes answered a bare 500 for them (live 2026-10-16: GLM-5.3 on Bedrock
    failing 1 call in 3). ``None`` for anything else, which keeps its own handling.

    ``public`` (``/v1``) leaves the AWS text out, like the ``/v1`` AWS envelope.

    A model call the agent's role may not make is named first
    (``agent.model_access_denied``): it reaches here as a ``runtimeClientError`` or a
    ``RuntimeError`` and is final, not "usually temporary". A runtime mount that
    failed (HTTP 424, "S3 mount failed: …") is named too (``agent.mount_failed``)."""
    from app.evaluation.service import transient_invoke_error

    mount = mount_failure(exc)
    if mount is not None:
        return mount
    denied = model_access_denied(exc, public=public)
    if denied is not None:
        return denied
    if isinstance(exc, AppError) or not transient_invoke_error(exc):
        return None
    code = aws_error_code(exc) if isinstance(exc, ClientError) else type(exc).__name__
    detail: dict[str, Any] = {"upstream_error": code, "retryable": True}
    if not public:
        detail["upstream_message"] = kept_reason(str(exc), 500)
    return AppError(
        "agent.upstream_error",
        f"the agent's model or runtime failed before answering ({code}) — usually "
        "temporary; send the turn again",
        detail,
        status_code=502,
    )


QUARANTINED = "agent.quarantined"
# AgentRuntimeQuarantineStatus: present only while a quarantine is applied, in force or
# being lifted. UNQUARANTINING still refuses invokes until it settles (AWS: "can take
# 5 minutes or more to take effect for all callers").
_QUARANTINE_REFUSING = frozenset({"QUARANTINING", "QUARANTINED", "UNQUARANTINING"})


def runtime_quarantine_status(agent: Agent, workspace: WorkspaceContext) -> str | None:
    """The runtime's ``quarantineStatus`` as AWS reports it now, else ``None``.

    Separate from ``quarantine_refusal`` so tests stub this one seam (an autouse
    fixture in ``tests/conftest.py`` does, keeping failure-path tests off real AWS)."""
    detail = rt.get_runtime(control_client(workspace), agent.resource_id or "")
    status = detail.get("quarantineStatus")
    return status if isinstance(status, str) else None


def quarantine_refusal(agent: Agent, workspace: WorkspaceContext) -> AppError | None:
    """The named 409 for a turn refused because the agent's runtime is quarantined.

    AWS Agent Registry can quarantine an auto-discovered AgentCore Runtime (re:Invent
    2026, ``QuarantineRegisteredWorkload``) from any account of the organization: the
    runtime then refuses new invocations and its running sessions are stopped. The
    invoke failure itself carries no stable code for it, so only on a failed turn is
    ``GetAgentRuntime.quarantineStatus`` read back — the happy path costs nothing.
    A Harness has no quarantine; ``None`` for it, for an undeployed agent, and when
    the readback itself fails (the original error then stands)."""
    if agent.method not in RUNTIME_SESSION_METHODS or is_discovered_harness(agent):
        return None
    if not agent.resource_id:
        return None
    try:
        status = runtime_quarantine_status(agent, workspace)
    except Exception:  # noqa: BLE001 — a failed probe must not mask the turn's error
        logger.debug("quarantine readback failed for agent %s", agent.id, exc_info=True)
        return None
    if status not in _QUARANTINE_REFUSING:
        return None
    return AppError(
        QUARANTINED,
        f"the agent's runtime is quarantined in AWS Agent Registry ({status}); it "
        "refuses new invocations until the quarantine is lifted",
        {"quarantine_status": status},
        status_code=409,
    )


def _refuse_unapprovable(agent: Agent, result: dict[str, Any], console_user: bool) -> None:
    """A non-console caller whose turn hit an approval-list tool gets the named
    error instead of an answer the runtime had to refuse a tool for."""
    if console_user:
        return
    asks = (result.get("approval_refused") or []) + (result.get("approval_required") or [])
    if asks:
        raise tool_approval_requires_console(
            tool=str(asks[0].get("tool") or ""), agent_id=agent.id,
        )


def _refuse_unapprovable_event(agent: Agent, event: dict[str, Any], console_user: bool) -> None:
    """The streaming twin of ``_refuse_unapprovable``: one event at a time."""
    if not console_user and event.get("event") in rt.APPROVAL_EVENTS:
        raise tool_approval_requires_console(
            tool=str((event.get("data") or {}).get("tool") or ""), agent_id=agent.id,
        )


def _parse_gateway_text(raw_text: str, session_id: str) -> dict[str, Any]:
    """Parse a gateway HTTP response body the SAME way ``rt.invoke_runtime_text``
    parses ``invoke_agent_runtime``: JSON ``{"result": ...}`` or an SSE stream via
    ``rt.flatten_sse_text``."""
    try:
        body = json.loads(raw_text)
    except (ValueError, TypeError):
        body = {"result": rt.flatten_sse_text(raw_text) or raw_text}
    if isinstance(body, dict) and body.get("error"):
        raise RuntimeError(f"runtime returned error: {body['error']}")
    text = body.get("result", "") if isinstance(body, dict) else str(body)
    return {"text": str(text), "session_id": session_id}


def _agent_workspace(
    agent: Agent, workspace: WorkspaceContext | None
) -> WorkspaceContext:
    """Where this agent's runtime lives.

    The agent row is authoritative, not the caller: both entrances (console chat
    and `/v1`) must reach the same account/region for the same agent. Callers that
    already resolved the workspace pass it, which also keeps the hot path free of
    an extra ledger read per turn.
    """
    return workspace if workspace is not None else context_for_workspace(agent.workspace_id)


def _user_trusting_gateways(
    configured: list[dict[str, Any]], workspace: WorkspaceContext,
) -> dict[str, str]:
    """Gateway ARN -> MCP URL for configured Gateways (besides launchpad-gw) that may
    carry the signed-in user's token this turn.

    A candidate is a deployed ``agentcore_gateway`` tool authenticated with the
    workspace M2M provider — the only outbound auth the platform maps for a
    CUSTOM_JWT Gateway. Each one is re-read now, not trusted from deploy time: a
    Gateway whose authorizer or interceptors changed since deploy stops receiving the
    user token and keeps its configured M2M identity. A read failure does the same.
    """
    resources = workspace.resources
    provider = resources.get("oauth_provider_arn")
    result: dict[str, str] = {}
    for tool in configured:
        if tool.get("type") != "agentcore_gateway":
            continue
        cfg = (tool.get("config") or {}).get("agentCoreGateway") or {}
        arn = str(cfg.get("gatewayArn") or "")
        oauth = (cfg.get("outboundAuth") or {}).get("oauth") or {}
        if not arn or arn == resources.get("gateway_arn") or not provider:
            continue
        if oauth.get("providerArn") != provider or arn == resources.get("kb_gateway_arn"):
            continue
        parts = arn.split(":")
        region, gateway_id = parts[3], arn.rsplit("/", 1)[-1]
        ctx = workspace if region == workspace.region else replace(workspace, region=region)
        try:
            gateway = gateway_api.get_gateway(control_client(ctx), gateway_id)
        except (ClientError, BotoCoreError) as exc:
            logger.warning("user gateway %s unreadable, keeping M2M identity: %s", arn, exc)
            continue
        if gateway.get("gatewayArn") == arn and gateway.get("gatewayUrl") and \
                user_gateways.trusts_workspace_users(gateway, resources):
            result[arn] = str(gateway["gatewayUrl"])
    return result


def harness_user_overrides(
    agent: Agent, workspace: WorkspaceContext, access_token: str | None,
    *, coa_tool: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pair invocation ToolConfigs with selectors using their actual names.

    ``access_token`` (the signed-in user's workspace-pool JWT) swaps the user-trusting
    Gateways; ``coa_tool`` (``context_layer_support.harness_tool``) adds the COA MCP
    server carrying the member's COA token, and ``@coa`` to the selectors. With a COA
    tool the deployed configuration is always read back, so the override REPLACES
    nothing it should keep (KB gateway, registry MCP servers, inline functions). So it
    is for a context layer in gateway mode, whose managed COA gateway is a deployed
    attachment the spec does not name (and its selector is kept under an explicit
    list)."""
    spec = agent.spec or {}
    explicit = spec.get("allowed_tools")
    configured: list[dict[str, Any]] | None = None
    detail: dict[str, Any] = {}
    has_gateways = any(tool.get("type") == "gateway" for tool in spec.get("tools") or [])
    coa_gateway = context_layer_support.uses_gateway(spec)
    # a bound Agent Context is a deployed remote_mcp tool the spec's tool list does not
    # name: read the deployed configuration back so the override keeps it
    agent_context = agent_context_support.ref_of(spec) is not None
    if coa_tool is not None or coa_gateway or agent_context or has_gateways or (
        explicit is not None and any(p.startswith("@") or "/" in p for p in explicit)
    ):
        # The spec's Gateway label is not its resolved Harness alias. Read the
        # deployed aliases and preserve other Gateways' resolved auth configs.
        detail = hc.get_harness(control_client(workspace), agent.resource_id)
        configured = detail.get("tools") or []
        if access_token:
            tools = hc.user_authenticated_tools(
                spec, workspace.resources, access_token, configured_tools=configured,
                workspace_id=workspace.id,
                user_gateways=_user_trusting_gateways(configured, workspace),
            )
        else:  # the COA tool alone: every deployed tool exactly as configured
            tools = [dict(tool) for tool in configured]
    else:
        tools = hc.user_authenticated_tools(
            spec, workspace.resources, access_token or "", workspace_id=workspace.id,
        )
    if len({tool["name"] for tool in tools}) != len(tools):
        raise ValueError("authenticated Gateway alias conflicts with another configured tool")
    names = {
        before["name"]: after["name"]
        for before, after in zip(configured or [], tools, strict=configured is not None)
    }
    deployed = detail.get("allowedTools")
    if explicit is None and isinstance(deployed, list) and deployed:
        # InvokeHarness.allowedTools REPLACES the configured list, so replay the one
        # the deploy derived — target-scoped per Registry record — under the request's
        # aliases. Re-deriving from the swapped tools would select the WHOLE user
        # Gateway (every target), and a stale alias would select nothing at all.
        allowed = remap_tool_patterns(deployed, names)
    elif explicit is None:
        allowed = selected_tool_patterns(
            tools, bool(spec.get("skills")), spec.get("native_tools") or [],
        )
    else:
        allowed = remap_tool_patterns(explicit, names)
        # Retain deployment's mounted-KB support even under an explicit override.
        if spec.get("knowledge_bases"):
            kb_arn = workspace.resources.get("kb_gateway_arn")
            for tool in tools:
                gateway = tool.get("config", {}).get("agentCoreGateway") or {}
                if kb_arn and gateway.get("gatewayArn") == kb_arn:
                    pattern = f"@{tool['name']}"
                    if pattern not in allowed:
                        allowed.append(pattern)
    # the swapped user Gateway is a remote_mcp server: its tool part is qualified
    swapped = {
        after["name"] for before, after in zip(configured or [], tools, strict=False)
        if before.get("type") == "agentcore_gateway" and after.get("type") == "remote_mcp"
    }
    allowed = qualify_remote_selectors(allowed, swapped)
    selector = context_layer_support.GATEWAY_SELECTOR
    if coa_gateway and selector not in allowed and any(
        tool["name"] == context_layer_support.GATEWAY_ALIAS for tool in tools
    ):
        allowed = [*allowed, selector]  # as at deploy: an explicit list keeps the layer
    if agent_context and any(t["name"] == agent_context_support.SERVER_NAME for t in tools):
        # as at deploy: an explicit list keeps the Agent Context's opened tools
        allowed = [*allowed, *(sel for sel in agent_context_support.harness_selectors(spec)
                               if sel not in allowed)]
    if coa_tool is not None:
        if any(tool["name"] == coa_tool["name"] for tool in tools):
            raise ValueError(
                f"a deployed tool is already named {coa_tool['name']!r}, the COA context "
                "layer's tool name — rename it and re-publish the agent"
            )
        tools = [*tools, coa_tool]
        # one selector exposes all six COA tools (the model sees coa_<tool>);
        # appended after any remap, so an explicit list keeps its own patterns
        if context_layer_support.HARNESS_SELECTOR not in allowed:
            allowed = [*allowed, context_layer_support.HARNESS_SELECTOR]
    return {"tools": tools, "allowedTools": allowed}


def harness_turn_overrides(
    agent: Agent,
    workspace: WorkspaceContext,
    *,
    gateway_access_token: str | None = None,
    runtime_user_id: str | None = None,
    console_user: bool = True,
    session_id: str | None = None,
    user_role: str | None = None,
    user_email: str | None = None,
) -> dict[str, Any]:
    """The per-turn ``InvokeHarness`` overrides: ``{tools, allowedTools}``, ``{}``
    when the deployed configuration applies unchanged, or ``{"auth_required":
    notice}`` when the member must consent to COA before the turn can run.

    An agent without a context layer gets exactly what it always got. One with a
    layer fetches the member's COA token (``context_layer_tokens``) for
    ``runtime_user_id`` — the signed-in console username — and fails closed with
    ``identity.as_user_requires_console`` when there is none (``/v1``, evaluation).
    One in gateway mode goes through ``_gateway_turn_overrides`` instead
    (``user_role`` / ``user_email``: the signed-in member's, for their pool JWT).
    """
    if not context_layer_support.attached(agent.spec):
        if gateway_access_token:
            return harness_user_overrides(agent, workspace, gateway_access_token)
        return {}
    if context_layer_support.uses_gateway(agent.spec):
        return _gateway_turn_overrides(
            agent, workspace, gateway_access_token=gateway_access_token,
            username=runtime_user_id, role=user_role, email=user_email,
            console_user=console_user, session_id=session_id or "",
        )
    from app.services import context_layer_tokens

    grant = context_layer_tokens.turn_token(
        workspace, runtime_user_id, console_user=console_user,
        agent_id=agent.id, session_id=session_id or "",
    )
    if isinstance(grant, context_layer_tokens.AuthNeeded):
        return {"auth_required": context_layer_tokens.auth_notice(grant, agent.id)}
    return harness_user_overrides(
        agent, workspace, gateway_access_token,
        coa_tool=context_layer_support.harness_tool(grant.layer.mcp_url, grant.value),
    )


def _gateway_turn_overrides(
    agent: Agent,
    workspace: WorkspaceContext,
    *,
    gateway_access_token: str | None,
    username: str | None,
    role: str | None,
    email: str | None,
    console_user: bool,
    session_id: str,
) -> dict[str, Any]:
    """A gateway-mode Harness turn (``context_layer.via = "gateway"``).

    1. The consent gate (``context_layer_gateway.gateway_turn_auth``, a blocking
       preflight through the managed gateway — every caller already runs off the event
       loop): ``{"auth_required": notice}`` ends the turn before InvokeHarness. No
       console user (``/v1``, evaluation; also a caller that did not say which role the
       member signed in with) ⇒ ``identity.as_user_requires_console``.
    2. The swap: the deployed ``launchpad_coa_gw`` attachment becomes a ``remote_mcp``
       server carrying the member's pool JWT (``harness_user_overrides``; the gateway
       is re-read and must still trust the workspace pool). The router's token, or the
       one the gate just minted (``policy_identity``'s per-process cache).
    3. Fail closed when the swap did not happen: the deployed configuration lacks the
       attachment (re-publish), or the gateway could not be verified. The turn never
       reaches COA's gateway with the workspace M2M identity.

    No COA token is fetched by the backend in this mode.
    """
    from app.services import context_layer_gateway, policy_identity

    gate = context_layer_gateway.gateway_turn_auth(
        agent, workspace, username=username, role=role or "", email=email,
        session_id=session_id, console_user=console_user and bool(role),
    )
    if gate is not None:
        return gate
    token = gateway_access_token or policy_identity.gateway_user_token(
        workspace, str(username), str(role), email,
        min_valid_s=context_layer_gateway.CONSENT_JWT_MIN_VALID_S,
    )
    overrides = harness_user_overrides(agent, workspace, token)
    alias = context_layer_support.GATEWAY_ALIAS
    coa = next((tool for tool in overrides["tools"] if tool.get("name") == alias), None)
    if coa is None:
        raise context_layer_gateway.gateway_unavailable(
            "this agent's deployed configuration does not attach the managed COA gateway: "
            "re-publish it to reach the context layer through the gateway"
        )
    remote = (coa.get("config") or {}).get("remoteMcp") or {}
    if (
        coa.get("type") != "remote_mcp"
        or not token
        or (remote.get("headers") or {}).get("Authorization") != f"Bearer {token}"
    ):
        # swapped means: a remote_mcp server carrying exactly this member's JWT — not an
        # unswapped M2M attachment, nor some other server that happens to bear the alias
        raise context_layer_gateway.gateway_unavailable(
            "the managed COA gateway could not be verified for this turn (it is missing, "
            "or no longer trusts the workspace's users): try again, or ask an "
            "administrator to repair it on the Context Layer page"
        )
    return overrides


def _runtime_gateway_mode(agent: Agent) -> bool:
    """A Strands (``zip_runtime``) agent reaching its context layer through the managed
    COA gateway (``context_layer.via = "gateway"``): its turns go through
    ``_runtime_gateway_gate`` before the runtime is invoked."""
    return agent.method == "zip_runtime" and context_layer_support.uses_gateway(agent.spec)


def _runtime_gateway_gate(
    agent: Agent,
    workspace: WorkspaceContext,
    *,
    gateway_access_token: str | None,
    username: str | None,
    role: str | None,
    email: str | None,
    console_user: bool,
    session_id: str,
) -> tuple[dict[str, Any] | None, str]:
    """A gateway-mode Strands turn: ``(notice, "")`` ends it at the auth card before
    the runtime is invoked; ``(None, jwt)`` runs it with the member's pool JWT as the
    payload's ``gateway_access_token``, the bearer the generated runtime presents to the
    managed gateway (``CONTEXT_GATEWAY``).

    The same gate as a Harness turn (``_gateway_turn_overrides``): a blocking preflight
    (every caller runs off the event loop), ``identity.as_user_requires_console`` for
    ``/v1``, evaluation and a caller that did not say the member's role. The JWT is the
    router's, or the one the gate just minted (``policy_identity``'s per-process cache,
    with the consent margin), so the preflight and the turn carry one token. The runtime
    has no machine-identity fallback toward COA's gateway, and neither does this: no
    token, no turn. No COA token is fetched by the backend in this mode.
    """
    from app.services import context_layer_gateway, policy_identity

    gate = context_layer_gateway.gateway_turn_auth(
        agent, workspace, username=username, role=role or "", email=email,
        session_id=session_id, console_user=console_user and bool(role),
    )
    if gate is not None:
        return gate["auth_required"], ""
    token = gateway_access_token or policy_identity.gateway_user_token(
        workspace, str(username), str(role), email,
        min_valid_s=context_layer_gateway.CONSENT_JWT_MIN_VALID_S,
    )
    if not token:
        raise context_layer_gateway.gateway_unavailable(
            "the managed COA gateway could not be reached as you this turn: try again"
        )
    return None, token


def _invoke_via_stable_endpoint(
    route: dict[str, Any],
    prompt: str,
    session_id: str | None,
    actor_id: str,
    workspace: WorkspaceContext,
    runtime_user_id: str | None = None,
    gateway_access_token: str | None = None,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    delegated_user: str | None = None,
) -> dict[str, Any]:
    """Direct-invoke the runtime pinned to the stable endpoint (= v_current).

    Used both as the fail-safe for a gateway error and as the primary path while a
    canary is still provisioning (stable endpoint stood up, gateway A/B not live
    yet) — either way production serves the tested control version, never DEFAULT
    (which the candidate mint already rolled to the untested candidate)."""
    kwargs: dict[str, Any] = {
        "session_id": session_id,
        "actor_id": actor_id,
        "qualifier": route["stable_endpoint"],
        "runtime_user_id": runtime_user_id,
    }
    if gateway_access_token:
        kwargs["gateway_access_token"] = gateway_access_token
    if context:
        kwargs["context"] = context
    if tool_approvals is not None:
        kwargs["tool_approvals"] = tool_approvals
    if delegated_user:
        kwargs["delegated_user"] = delegated_user
    return rt.invoke_runtime_text(data_client(workspace), route["arn"], prompt, **kwargs)


def _invoke_via_canary(
    route: dict[str, Any],
    prompt: str,
    session_id: str | None,
    actor_id: str,
    workspace: WorkspaceContext,
    runtime_user_id: str | None = None,
    gateway_access_token: str | None = None,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    delegated_user: str | None = None,
) -> dict[str, Any]:
    """Route a real invocation for an active canary.

    Two forms (see ``canary_service.active_canary_route``):

    - **live gateway** (``gateway_url`` + ``control_target`` present) — POST
      through the canary gateway, which assigns a variant by sticky session id and
      splits by weight. A gateway error is control-safe: fall back to the stable
      endpoint (v_current), NOT DEFAULT (the untested candidate).
    - **provisioning** (stable endpoint only, no live gateway yet) — direct-invoke
      the stable endpoint so production stays on v_current during setup.
    """
    if not (route.get("gateway_url") and route.get("control_target")):
        return _invoke_via_stable_endpoint(
            route,
            prompt,
            session_id,
            actor_id,
            workspace,
            runtime_user_id,
            gateway_access_token,
            context,
            tool_approvals,
            delegated_user,
        )
    # Runtime session ids must be ≥33 chars (spike); mint one when absent/short.
    sticky = session_id if (session_id and len(session_id) >= 33) else rt.new_session_id()
    url = f"{route['gateway_url'].rstrip('/')}/{route['control_target']}/invocations"
    try:
        # Same body shape service.send_gateway_traffic posts to the gateway.
        body = {"prompt": prompt, "sessionId": sticky}
        if gateway_access_token:
            body["actor_id"] = actor_id
            body["gateway_access_token"] = gateway_access_token
        if context:
            body["context"] = context
        if tool_approvals is not None:
            body["tool_approvals"] = tool_approvals
        if delegated_user:
            body["launchpad_user"] = delegated_user
        response = gateway.sigv4_post(
            url, body, workspace, session_id=sticky, user_id=runtime_user_id or actor_id,
        )
        if response.status_code != 200:
            raise RuntimeError(f"gateway route returned HTTP {response.status_code}")
        return _parse_gateway_text(response.text, sticky)
    except Exception as exc:
        logger.warning(
            "canary gateway route failed (%s); falling back to stable endpoint %s",
            exc,
            route.get("stable_endpoint"),
        )
        return _invoke_via_stable_endpoint(
            route,
            prompt,
            session_id,
            actor_id,
            workspace,
            runtime_user_id,
            gateway_access_token,
            context,
            tool_approvals,
            delegated_user,
        )


def _invoke_harness_via_canary(
    route: dict[str, Any],
    prompt: str,
    session_id: str | None,
    actor_id: str,
    workspace: WorkspaceContext,
    harness_kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Route a real Harness invocation for an active Harness canary.

    Live gateway → POST the InvokeHarness body through the canary gateway's control
    target (``/<target>/``, no ``/invocations``), which assigns a variant by sticky
    session id; the reply is the raw Harness event stream. A gateway error — and the
    provisioning window before the A/B test exists — serves the control endpoint
    (the version under test's baseline), never DEFAULT (the treatment)."""
    sticky = session_id if (session_id and len(session_id) >= 33) else hc.new_session_id()

    def via_control() -> dict[str, Any]:
        return hc.invoke_harness_text(
            data_client(workspace), route["arn"], prompt,
            session_id=sticky, actor_id=actor_id, qualifier=route["stable_endpoint"],
            **harness_kwargs,
        )

    if not (route.get("gateway_url") and route.get("control_target")):
        return via_control()
    url = (f"{route['gateway_url'].rstrip('/')}/{route['control_target']}"
           f"{canary_harness.TARGET_PATH_SUFFIX}")
    body = canary_harness.invoke_body(
        prompt, actor_id=actor_id, tools=harness_kwargs.get("tools"),
        allowed_tools=harness_kwargs.get("allowed_tools"),
    )
    try:
        response = gateway.sigv4_post(
            url, body, workspace, session_id=sticky,
            user_id=harness_kwargs.get("runtime_user_id") or actor_id,
        )
        if response.status_code != 200:
            raise RuntimeError(f"gateway route returned HTTP {response.status_code}")
        return {"text": hc.event_stream_text(response.content), "session_id": sticky}
    except Exception as exc:
        logger.warning(
            "harness canary gateway route failed (%s); falling back to control endpoint %s",
            exc,
            route.get("stable_endpoint"),
        )
        return via_control()


def _bearer_token_for(
    agent: Agent,
    workspace: WorkspaceContext,
    caller_bearer_token: str | None,
) -> tuple[str, str]:
    """The bearer a JWT-mode agent's invoke sends, and which caller it names.

    Console Chat with "invoke as me" passes the signed-in user's Cognito JWT
    (``policy_identity.gateway_user_token``) → ``user_jwt``; every other caller
    (Chat with the toggle off, public /v1, evaluation runs) sends the workspace
    M2M client_credentials token → ``m2m``. ``m2m_bearer_token`` raises a named
    error when that client is not configured — deliberately no SigV4 fallback,
    which the JWT-mode runtime would just 403. The kind is what the as_user
    consent completion needs: under a JWT authorizer the token vault keys the
    user on the inbound JWT, so leg 4 must present a JWT of the same subject —
    which is why an as_user ask on an ``m2m`` call is refused, never recorded.
    """
    caller = oauth_sessions.CALLER_USER_JWT if caller_bearer_token else oauth_sessions.CALLER_M2M
    # both tokens come from the workspace pool: an agent on another IdP is
    # refused by name here rather than by a bare authorizer 403
    inbound_auth_service.require_platform_reachable(agent, workspace, caller)
    if caller_bearer_token:
        return caller_bearer_token, caller
    return inbound_auth_service.m2m_bearer_token(workspace), caller


def _bearer_kwargs(
    agent: Agent,
    actor_id: str,
    runtime_user_id: str | None,
    gateway_access_token: str | None,
    attachments: PreparedAttachments | None,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    delegated_user: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    """The optional payload fields of a bearer invoke, plus the ledger user the
    as_user bookkeeping keys on (the Launchpad user, as on the SigV4 path —
    only the vault's view of the user moves to the JWT subject)."""
    ledger_user = _runtime_user_id(agent, actor_id, runtime_user_id)
    kwargs: dict[str, Any] = {}
    if gateway_access_token:
        kwargs["gateway_access_token"] = gateway_access_token
    if attachments and attachments.native:
        kwargs["attachments"] = attachments.native
    if context:
        kwargs["context"] = context
    if tool_approvals is not None:
        kwargs["tool_approvals"] = tool_approvals
    if delegated_user:
        kwargs["delegated_user"] = delegated_user
    force_reauth = _pending_force_reauth(agent, ledger_user)
    if force_reauth:
        kwargs["force_reauth_providers"] = force_reauth
    return kwargs, ledger_user


def _bearer_auth_error(exc: rt.RuntimeBearerAuthError, agent: Agent) -> AppError:
    """Translate an authorizer rejection into a hint the console can act on."""
    config = (agent.inbound_auth_config or {}).get("jwt") or {}
    return AppError(
        "agent.inbound_auth_rejected",
        f"the runtime's JWT authorizer rejected the call (HTTP {exc.status_code}) "
        "— the token's client_id/aud/scope/claims must satisfy the deployed "
        "authorizer",
        {
            "status_code": exc.status_code,
            "allowed_clients": config.get("allowed_clients") or [],
            "allowed_audience": config.get("allowed_audience") or [],
            "allowed_scopes": config.get("allowed_scopes") or [],
            "custom_claims": [
                claim.get("name") for claim in config.get("custom_claims") or []
            ],
            "detail": exc.detail,
        },
        status_code=403,
    )


LIVE_ENDPOINT = "live"


def production_endpoint(agent: Agent) -> dict[str, str]:
    """The `qualifier` production traffic uses: the named `live` endpoint once the
    agent is migrated (it only moves when a release is decided), else DEFAULT —
    the historical behaviour (docs/agent-dlc-design.md §6)."""
    if getattr(agent, "endpoint_mode", None) == "live":
        return {"qualifier": LIVE_ENDPOINT}
    return {}


def invoke_agent_text(
    agent: Agent,
    prompt: str,
    session_id: str | None = None,
    actor_id: str = "default",
    runtime_user_id: str | None = None,
    gateway_access_token: str | None = None,
    workspace: WorkspaceContext | None = None,
    attachments: PreparedAttachments | None = None,
    bearer_token: str | None = None,
    console_user: bool = True,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    user_role: str | None = None,
    user_email: str | None = None,
    delegated_user: str | None = None,
    prompt_note: str | None = None,
) -> dict[str, Any]:
    """The single entry point both entrances share (console chat and `/v1`).

    ``console_user=False`` marks a caller with no signed-in console user (public
    /v1): an as_user consent ask is then refused by name instead of recorded (see
    ``_record_auth_sessions``).

    ``context`` is this turn's ``{{variable}}`` values (strands-builder SB-1), sent
    in the runtime payload; the Harness and A2A paths have no variables and ignore it.

    ``tool_approvals`` (``{interactive, approved[]}``, strands-builder SB-2) is sent
    by console chat turns only. A non-console caller (``console_user=False``) whose
    turn hits an approval-list tool gets ``agent.tool_approval_requires_console``.
    Unset, a console turn sends what ``CONSOLE_TOOL_APPROVALS`` holds.

    ``user_role`` / ``user_email``: the signed-in member's, for a context layer in
    gateway mode (``harness_turn_overrides``, ``_runtime_gateway_gate``).

    ``delegated_user``: the signed-in console username, from the console entrances
    only; sent as the payload's ``launchpad_user`` to an agent that calls other
    agents (``delegated_user_for``), never for ``console_user=False``.

    ``prompt_note`` is the platform's own word to the agent, sent below the prompt (a
    channel: the message carried a file nobody reads). It is added after the curated
    answers were matched, which see only what the person wrote.

    T12: when the agent opted into PII protection, both ends of the turn are
    screened — the prompt before dispatch (so a `block` refusal costs no model call)
    and the answer before it is returned. The text is the answer that is screened:
    an ``output_schema`` agent's parsed ``structured`` object is dropped, never
    returned unscreened, and so is a delegating turn's ``delegation_trace`` (it
    quotes Specialist replies).

    The agent's project's monthly budget is checked first (409
    ``project.budget_exhausted``, ``project_quotas.assert_budget``): every entrance
    — console, ``/v1``, channels — is refused here, before any model call.
    """
    from app.services.context_gateway import check_invoke
    from app.services.project_quotas import assert_agent_budget
    assert_agent_budget(agent)
    check_invoke(agent, workspace)
    tool_approvals = _turn_approvals(tool_approvals, console_user)
    delegated_user = delegated_user_for(agent, delegated_user, console_user)
    screen = guardrail.guardrail_config(agent.spec)
    if screen:
        ctx = _agent_workspace(agent, workspace)
        text = attachments.prompt(prompt) if attachments else prompt
        prompt = guardrail.screen(
            text, source="INPUT", mode=screen["mode"], workspace=ctx
        ).text
    # T35: a curated answer short-circuits the model call. It runs AFTER the input
    # screen (a `block` agent still refuses PII, an `anonymize` agent matches on the
    # masked text) and its answer is NOT output-screened — it is owner-authored.
    if not attachments:
        hit = answer_rules.match_for_agent(agent, prompt)
        if hit is not None:
            return {
                "text": hit.answer,
                "session_id": session_id or hc.new_session_id(),
                "answered_by": "rule",
                "rule": {"id": hit.rule_id, "name": hit.name},
            }
    if prompt_note:
        prompt = f"{prompt}\n\n{prompt_note}"
    try:
        result = _dispatch_invoke(
            agent,
            prompt,
            session_id=session_id,
            actor_id=actor_id,
            runtime_user_id=runtime_user_id,
            gateway_access_token=gateway_access_token,
            workspace=workspace,
            attachments=attachments,
            # the screened prompt already carries the attachment preamble
            prompt_prepared=screen is not None,
            bearer_token=bearer_token,
            console_user=console_user,
            context=context,
            tool_approvals=tool_approvals,
            user_role=user_role,
            user_email=user_email,
            delegated_user=delegated_user,
        )
    except AppError:
        raise
    except Exception as exc:
        refusal = quarantine_refusal(agent, _agent_workspace(agent, workspace))
        if refusal is not None:
            raise refusal from exc
        raise
    if screen:
        result.pop("structured", None)
        # Delegation: the trace quotes Specialist replies, which are not screened
        result.pop("delegation_trace", None)
    if screen and isinstance(result.get("text"), str):
        result["text"] = guardrail.screen(
            result["text"],
            source="OUTPUT",
            mode=screen["mode"],
            workspace=_agent_workspace(agent, workspace),
        ).text
    return result


def _dispatch_invoke(
    agent: Agent,
    prompt: str,
    session_id: str | None = None,
    actor_id: str = "default",
    runtime_user_id: str | None = None,
    gateway_access_token: str | None = None,
    workspace: WorkspaceContext | None = None,
    attachments: PreparedAttachments | None = None,
    prompt_prepared: bool = False,
    bearer_token: str | None = None,
    console_user: bool = True,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    user_role: str | None = None,
    user_email: str | None = None,
    delegated_user: str | None = None,
) -> dict[str, Any]:
    require_invoke_capability(agent)
    refuse_assistant_session(agent, session_id)
    assert_session_id_compatible(agent, session_id)
    workspace = _agent_workspace(agent, workspace)
    if _runtime_gateway_mode(agent):
        notice, gateway_access_token = _runtime_gateway_gate(
            agent, workspace, gateway_access_token=gateway_access_token,
            username=runtime_user_id, role=user_role, email=user_email,
            console_user=console_user, session_id=session_id or "",
        )
        if notice is not None:
            # the consent the member owes COA: the runtime is not invoked this turn
            return {"text": "", "session_id": session_id or hc.new_session_id(),
                    "auth_required": [notice]}
    if attachments and not prompt_prepared:
        prompt = attachments.prompt(prompt)
    # A JWT-mode runtime accepts Bearer only — SigV4 InvokeAgentRuntime 403s.
    # The bearer path bypasses canary gateway routing (the canary gateway signs
    # SigV4 toward the runtime), so canaries and JWT inbound are mutually
    # exclusive.
    if inbound_auth_service.is_jwt_mode(agent):
        token, caller_kind = _bearer_token_for(agent, workspace, bearer_token)
        kwargs, ledger_user = _bearer_kwargs(
            agent, actor_id, runtime_user_id, gateway_access_token, attachments, context,
            tool_approvals, delegated_user,
        )
        try:
            result = rt.invoke_runtime_text_bearer(
                workspace.region,
                agent.arn,
                token,
                prompt,
                session_id=session_id,
                actor_id=actor_id,
                **kwargs,
                **production_endpoint(agent),
            )
        except rt.RuntimeBearerAuthError as exc:
            raise _bearer_auth_error(exc, agent) from exc
        if result.get("auth_required"):
            result["auth_required"] = _record_auth_sessions(
                agent, ledger_user, result["auth_required"], caller_kind=caller_kind,
                console_user=console_user,
            )
        _refuse_unapprovable(agent, result, console_user)
        return result
    # An imported harness carries the harness ARN, so it invokes exactly like a
    # launchpad-deployed one — InvokeHarness, never InvokeAgentRuntime.
    if agent.method == "harness" or is_discovered_harness(agent):
        harness_kwargs: dict[str, Any] = {}
        if runtime_user_id:
            harness_kwargs["runtime_user_id"] = runtime_user_id
        overrides = harness_turn_overrides(
            agent, workspace, gateway_access_token=gateway_access_token,
            runtime_user_id=runtime_user_id, console_user=console_user, session_id=session_id,
            user_role=user_role, user_email=user_email,
        )
        if "auth_required" in overrides:
            # the consent the member owes COA: nothing is invoked this turn
            asks = [overrides["auth_required"]]
            return {"text": "", "session_id": session_id or hc.new_session_id(),
                    "auth_required": asks}
        if overrides:
            harness_kwargs["tools"] = overrides["tools"]
            harness_kwargs["allowed_tools"] = overrides["allowedTools"]
        # a COA token only ever travels to COA: never through a canary gateway
        layered = context_layer_support.attached(agent.spec)
        route = None if layered else canary_service.active_canary_route(agent.id)
        if route is not None and route.get("kind") == "harness":
            return _invoke_harness_via_canary(
                route, prompt, session_id, actor_id, workspace, harness_kwargs,
            )
        return hc.invoke_harness_text(
            data_client(workspace),
            agent.arn,
            prompt,
            session_id=session_id,
            actor_id=actor_id,
            **harness_kwargs,
            **production_endpoint(agent),
        )
    if agent.method in ("zip_runtime", "studio", "container", "byoc", DISCOVERED_METHOD):
        # A2A-protocol runtimes speak JSON-RPC; the A2A server owns
        # conversation state (no actor_id/memory envelope) and can't be canaried
        if (agent.spec or {}).get("protocol") == "a2a":
            files = (
                {"attachments": attachments.native} if attachments and attachments.native else {}
            )
            return rt.invoke_a2a_text(
                data_client(workspace), agent.arn, prompt, session_id=session_id, **files,
            )
        # During an active canary, real production traffic for this agent flows
        # through the canary's gateway; otherwise the path below is unchanged.
        route = canary_service.active_canary_route(agent.id)
        if route is not None:
            if attachments and attachments.native:
                raise AppError(
                    "chat.attachment_canary_unsupported",
                    "Native attachments are unavailable during a canary.", status_code=409,
                )
            result = _invoke_via_canary(
                route,
                prompt,
                session_id,
                actor_id,
                workspace,
                runtime_user_id,
                gateway_access_token,
                context,
                tool_approvals,
                delegated_user,
            )
            _refuse_unapprovable(agent, result, console_user)
            return result
        resolved_user = _runtime_user_id(agent, actor_id, runtime_user_id)
        kwargs: dict[str, Any] = {
            "session_id": session_id,
            "actor_id": actor_id,
            "runtime_user_id": resolved_user,
        }
        if gateway_access_token:
            kwargs["gateway_access_token"] = gateway_access_token
        if attachments and attachments.native:
            kwargs["attachments"] = attachments.native
        if context:
            kwargs["context"] = context
        if tool_approvals is not None:
            kwargs["tool_approvals"] = tool_approvals
        if delegated_user:
            kwargs["delegated_user"] = delegated_user
        force_reauth = _pending_force_reauth(agent, resolved_user)
        if force_reauth:
            kwargs["force_reauth_providers"] = force_reauth
        result = rt.invoke_runtime_text(
            data_client(workspace), agent.arn, prompt, **kwargs, **production_endpoint(agent)
        )
        if result.get("auth_required"):
            result["auth_required"] = _record_auth_sessions(
                agent, resolved_user, result["auth_required"], console_user=console_user,
            )
        _refuse_unapprovable(agent, result, console_user)
        return result
    raise AppError(
        "agent.method_not_available",
        f"no invoke path for method '{agent.method}'",
        status_code=400,
    )


def stop_agent_session(
    agent: Agent,
    session_id: str,
    workspace: WorkspaceContext | None = None,
) -> dict[str, Any]:
    """End one live AgentCore Runtime session behind a conversation.

    Same method dispatch and data-plane client as the invoke path, so Chat ends the
    very session it talked to. AWS answering `ResourceNotFoundException` means the
    session already ended (explicitly, or by idle expiry) — reported as success
    with ``already_ended`` rather than as an error, because the caller's goal is
    reached either way. Any other `ClientError` propagates to the shared envelope
    mapping (a `RetryableConflictException` that outlived botocore's retries → 409).
    """
    if agent.method == "harness" or is_discovered_harness(agent):
        raise AppError(
            "chat.session_stop_unsupported",
            "the managed Harness service has no session-stop operation; "
            "start a new session instead",
            {"reason_code": "harness", "method": agent.method},
            status_code=409,
        )
    if agent.method not in RUNTIME_SESSION_METHODS or not agent.arn:
        raise AppError(
            "chat.session_stop_unsupported",
            f"no AgentCore Runtime session to stop for method '{agent.method}'",
            {"reason_code": "no-runtime", "method": agent.method},
            status_code=409,
        )
    workspace = _agent_workspace(agent, workspace)
    try:
        rt.stop_runtime_session(
            data_client(workspace), runtime_arn=agent.arn, session_id=session_id
        )
    except ClientError as exc:
        if aws_error_code(exc) != "ResourceNotFoundException":
            raise
        return {"ended": True, "already_ended": True}
    return {"ended": True, "already_ended": False}


def invoke_agent_events(
    agent: Agent,
    prompt: str,
    session_id: str | None = None,
    actor_id: str = "default",
    runtime_user_id: str | None = None,
    gateway_access_token: str | None = None,
    workspace: WorkspaceContext | None = None,
    attachments: PreparedAttachments | None = None,
    bearer_token: str | None = None,
    console_user: bool = True,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    user_role: str | None = None,
    user_email: str | None = None,
    delegated_user: str | None = None,
) -> Iterator[dict[str, Any]]:
    """``_invoke_agent_events``, with a quarantined runtime's refusal named.

    Only a failure before the first event is probed: a quarantine refuses the turn
    up front, and a stream that already delivered text keeps its own error."""
    from app.services.context_gateway import check_invoke
    check_invoke(agent, workspace)
    delivered = False
    try:
        for event in _invoke_agent_events(
            agent, prompt, session_id=session_id, actor_id=actor_id,
            runtime_user_id=runtime_user_id, gateway_access_token=gateway_access_token,
            workspace=workspace, attachments=attachments, bearer_token=bearer_token,
            console_user=console_user, context=context, tool_approvals=tool_approvals,
            user_role=user_role, user_email=user_email, delegated_user=delegated_user,
        ):
            delivered = True
            yield event
    except AppError:
        raise
    except Exception as exc:
        if not delivered:
            refusal = quarantine_refusal(agent, _agent_workspace(agent, workspace))
            if refusal is not None:
                raise refusal from exc
        raise


def _invoke_agent_events(
    agent: Agent,
    prompt: str,
    session_id: str | None = None,
    actor_id: str = "default",
    runtime_user_id: str | None = None,
    gateway_access_token: str | None = None,
    workspace: WorkspaceContext | None = None,
    attachments: PreparedAttachments | None = None,
    bearer_token: str | None = None,
    console_user: bool = True,
    context: dict[str, str] | None = None,
    tool_approvals: dict[str, Any] | None = None,
    user_role: str | None = None,
    user_email: str | None = None,
    delegated_user: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield native runtime events, with a buffered compatibility fallback.

    Claude SDK containers and generated Strands zip runtimes both emit the
    delta/tool/complete envelope over the Runtime SSE response, so they are
    parsed incrementally. A zip runtime deployed before its template streamed
    still answers a JSON ``{"result": ...}`` body, which the same parser turns
    into one delta — so the switch is safe for existing agents.
    ``console_user``, ``context``, ``tool_approvals``, ``user_role``, ``user_email``
    and ``delegated_user`` as on ``invoke_agent_text``: a gateway-mode Strands turn
    without the member's consent is one ``auth_required`` event, and the runtime is
    not invoked.
    """
    require_invoke_capability(agent)
    refuse_assistant_session(agent, session_id)
    assert_session_id_compatible(agent, session_id)
    tool_approvals = _turn_approvals(tool_approvals, console_user)
    delegated_user = delegated_user_for(agent, delegated_user, console_user)
    workspace = _agent_workspace(agent, workspace)
    if _runtime_gateway_mode(agent):
        notice, gateway_access_token = _runtime_gateway_gate(
            agent, workspace, gateway_access_token=gateway_access_token,
            username=runtime_user_id, role=user_role, email=user_email,
            console_user=console_user, session_id=session_id or "",
        )
        if notice is not None:
            yield {"event": "auth_required", "data": notice}
            return
    if inbound_auth_service.is_jwt_mode(agent):
        # Streaming parity with SigV4: the HTTPS response feeds the same body
        # parser, so tool/delta/auth_required arrive exactly as they do over
        # invoke_agent_runtime.
        token, caller_kind = _bearer_token_for(agent, workspace, bearer_token)
        if attachments:
            prompt = attachments.prompt(prompt)
        kwargs, ledger_user = _bearer_kwargs(
            agent, actor_id, runtime_user_id, gateway_access_token, attachments, context,
            tool_approvals, delegated_user,
        )
        try:
            for event in rt.stream_runtime_events_bearer(
                workspace.region,
                agent.arn,
                token,
                prompt,
                session_id=session_id,
                actor_id=actor_id,
                **kwargs,
                **production_endpoint(agent),
            ):
                if event.get("event") == "auth_required":
                    event = {
                        "event": "auth_required",
                        "data": _record_auth_sessions(
                            agent, ledger_user, [event["data"]], caller_kind=caller_kind,
                            console_user=console_user,
                        )[0],
                    }
                _refuse_unapprovable_event(agent, event, console_user)
                yield event
        except rt.RuntimeBearerAuthError as exc:
            raise _bearer_auth_error(exc, agent) from exc
        return
    streams_natively = (
        agent.method in NATIVE_STREAM_METHODS
        and (agent.spec or {}).get("protocol", "http") != "a2a"
    )
    if streams_natively and canary_service.active_canary_route(agent.id) is None:
        resolved_user = _runtime_user_id(agent, actor_id, runtime_user_id)
        kwargs: dict[str, Any] = {
            "session_id": session_id,
            "actor_id": actor_id,
            "runtime_user_id": resolved_user,
        }
        if gateway_access_token:
            kwargs["gateway_access_token"] = gateway_access_token
        if attachments:
            prompt = attachments.prompt(prompt)
            if attachments.native:
                kwargs["attachments"] = attachments.native
        if context:
            kwargs["context"] = context
        if tool_approvals is not None:
            kwargs["tool_approvals"] = tool_approvals
        if delegated_user:
            kwargs["delegated_user"] = delegated_user
        force_reauth = _pending_force_reauth(agent, resolved_user)
        if force_reauth:
            kwargs["force_reauth_providers"] = force_reauth
        # A platform-template runtime sends a heartbeat at least every 15 s, so its
        # stream is read with the short heartbeat timeout; a stream that stays silent
        # past it before sending anything is a stalled invocation (live 2026-10-13:
        # the runtime answered, nothing reached the caller) and is invoked once more.
        heartbeat = agent.method in HEARTBEAT_METHODS
        client = heartbeat_data_client(workspace) if heartbeat else data_client(workspace)
        for attempt in (1, 2):
            delivered = False
            try:
                for event in rt.stream_runtime_events(
                    client, agent.arn, prompt, **kwargs, **production_endpoint(agent)
                ):
                    if event.get("event") != "heartbeat":
                        delivered = True
                    if event.get("event") == "auth_required":
                        event = {
                            "event": "auth_required",
                            "data": _record_auth_sessions(
                                agent, resolved_user, [event["data"]], console_user=console_user,
                            )[0],
                        }
                    _refuse_unapprovable_event(agent, event, console_user)
                    yield event
                return
            except ReadTimeoutError:
                if not heartbeat or delivered or attempt == 2:
                    raise
                logger.warning(
                    "runtime stream for agent %s stayed silent past the heartbeat timeout; "
                    "invoking it once more", agent.id,
                )
        return

    extra: dict[str, Any] = {"attachments": attachments} if attachments else {}
    if not console_user:
        extra["console_user"] = False
    if context:
        extra["context"] = context
    if tool_approvals is not None:
        extra["tool_approvals"] = tool_approvals
    if delegated_user:
        extra["delegated_user"] = delegated_user
    if user_role:
        # a gateway-mode agent's text path gates again: a cache hit after the gate above
        extra["user_role"] = user_role
        extra["user_email"] = user_email
    result = invoke_agent_text(
        agent,
        prompt,
        session_id=session_id,
        actor_id=actor_id,
        runtime_user_id=runtime_user_id,
        gateway_access_token=gateway_access_token,
        workspace=workspace,
        **extra,
    )
    for ask in result.get("auth_required") or []:
        yield {"event": "auth_required", "data": ask}
    for kind in rt.APPROVAL_EVENTS:
        for ask in result.get(kind) or []:
            yield {"event": kind, "data": ask}
    text = result["text"]
    for index in range(0, len(text), BUFFERED_CHUNK_CHARS):
        yield {
            "event": "delta",
            "data": {"text": text[index : index + BUFFERED_CHUNK_CHARS]},
        }
    if result.get("structured") is not None:
        # an output_schema agent's parsed answer, as the native stream sends it
        yield {"event": "structured", "data": {"value": result["structured"]}}
