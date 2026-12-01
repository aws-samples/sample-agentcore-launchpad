"""Strands agent template renderer.

Placeholders use ``__LAUNCHPAD_*__`` markers instead of str.format so the
template stays brace-safe Python. Rendered output must always compile.

A *feature line* (``_feature_line``) is a template line that exists only for specs
with the feature: without it the whole line is dropped, so every other spec renders
byte-identically to the template before the line was added. The COA context layer's
gateway mode (``context_layer_support.render_context_gateway_source``) uses two.
"""

import re
from pathlib import Path

from app.schemas.agent import AgentSpec
from app.templates.attachment_support import render_attachment_source
from app.templates.context_layer_support import render_context_gateway_source
from app.templates.delegation_support import delegation_prompt_section
from app.templates.gateway_support import render_gateway_source, uses_gateway
from app.templates.identity_support import (
    IDENTITY_TEMPLATE,
    apply_turn_gate,
    render_identity_source,
    uses_identity,
    uses_turn_gate,
)
from app.templates.kb_support import (
    KB_DEEP_TOOL_NAME,
    KB_TOOL_NAME,
    kb_deep_tool_description,
    kb_prompt_section,
    kb_tool_description,
    mounted_kbs,
    render_direct_kb_source,
)
from app.templates.strands_agent.builder import apply_builder, builder_tool_descriptions
from app.templates.toolkits import (
    toolkit_source,
    toolkit_tool_descriptions,
    toolkit_tool_names,
)

TEMPLATE_DIR = Path(__file__).parent
# The COA context layer through the managed gateway (gateway mode): its client block,
# and the term adding its tools to the turn's tool list (``_turn_events``).
CONTEXT_GATEWAY_SOURCE = "__LAUNCHPAD_CONTEXT_GATEWAY_SOURCE__"
CONTEXT_GATEWAY_TOOLS_FN = "__LAUNCHPAD_CONTEXT_GATEWAY_TOOLS_FN__"


def _feature_line(source: str, marker: str, value: str) -> str:
    """The template line carrying ``marker``: the marker becomes ``value``, or, when
    ``value`` is empty (the spec lacks the feature), the whole line is removed."""
    if value:
        return source.replace(marker, value)
    return re.sub(rf"^[^\n]*{re.escape(marker)}[^\n]*\n", "", source, flags=re.M)


def _identity_source(spec: AgentSpec) -> str:
    """The outbound-auth block — also for a ``model_provider`` spec with no auth
    tool, whose provider key is read through the same token-vault helper
    (``resource_api_key``); it then carries no tool of its own."""
    source = render_identity_source(spec)
    if source or spec.model_provider is None:
        return source
    return (
        apply_turn_gate(IDENTITY_TEMPLATE.read_text(encoding="utf-8"), False)
        .strip()
        .replace("__LAUNCHPAD_IDENTITY_TOOLS__", "[]")
    )


def _notices_fn(spec: AgentSpec) -> str:
    # tool hooks queue approval asks next to the identity block's auth asks
    if spec.tool_hooks is not None:
        return "launchpad_turn_notices"
    return "identity_drain_auth_notices" if uses_identity(spec) else "lambda: []"


def render_main_py(spec: AgentSpec) -> str:
    # SB-1 builder markers first: their lines vanish for a spec that sets none.
    # The COA turn gate renders only for a spec with the context layer attached,
    # so every older spec keeps rendering byte-identical code.
    source = apply_turn_gate(
        apply_builder((TEMPLATE_DIR / "main.py.tmpl").read_text(encoding="utf-8"), spec),
        uses_turn_gate(spec),
    )
    # Feature lines next, before any spec text (the system prompt) is in the source.
    context_gateway = render_context_gateway_source(spec)
    source = _feature_line(
        source, CONTEXT_GATEWAY_SOURCE, context_gateway and context_gateway + "\n\n"
    )
    source = _feature_line(
        source, CONTEXT_GATEWAY_TOOLS_FN, "context_gateway_tools" if context_gateway else ""
    )
    kbs = mounted_kbs(spec)
    # Both KB tools land in DEFAULT_TOOL_DESCRIPTIONS so the config-bundle A/B
    # contract can tune each one; spec overrides still win (they merge after).
    kb_descriptions = (
        {
            KB_TOOL_NAME: kb_tool_description(kbs),
            KB_DEEP_TOOL_NAME: kb_deep_tool_description(kbs),
        }
        if kbs
        else {}
    )
    system_prompt = (
        spec.system_prompt + kb_prompt_section(kbs) + delegation_prompt_section(spec)
    )
    # Toolkit tools are registered by *name* (the functions are inlined just above
    # the assignment), so this renders as a Python list literal, not a repr.
    toolkit_tools = "[" + ", ".join(toolkit_tool_names(list(spec.toolkits))) + "]"
    return (
        source.replace("__LAUNCHPAD_ATTACHMENT_SOURCE__", render_attachment_source())
        .replace("__LAUNCHPAD_SKILLS_ENABLED__", repr(bool(spec.skills)))
        .replace("__LAUNCHPAD_AGENT_NAME__", spec.name)
        .replace("__LAUNCHPAD_MODEL_ID__", spec.model_id)
        .replace("__LAUNCHPAD_MODEL_SOURCE__", spec.model_source)
        .replace("__LAUNCHPAD_SYSTEM_PROMPT__", repr(system_prompt))
        .replace("__LAUNCHPAD_DIRECT_KB_SOURCE__", render_direct_kb_source(kbs))
        .replace("__LAUNCHPAD_KB_TOOL_DESCRIPTIONS__", repr(kb_descriptions))
        .replace("__LAUNCHPAD_TOOLKIT_SOURCE__", toolkit_source(list(spec.toolkits)))
        .replace("__LAUNCHPAD_GATEWAY_SOURCE__", render_gateway_source(spec))
        .replace(
            "__LAUNCHPAD_GATEWAY_TOOLS_FN__",
            "gateway_tools" if uses_gateway(spec) else "lambda _stack, _user_token=None: []",
        )
        .replace("__LAUNCHPAD_IDENTITY_SOURCE__", _identity_source(spec))
        .replace(
            "__LAUNCHPAD_IDENTITY_TOOLS_FN__",
            "identity_tools"
            if uses_identity(spec)
            else 'lambda _stack, _session_id="", _force_reauth=(): []',
        )
        .replace("__LAUNCHPAD_IDENTITY_NOTICES_FN__", _notices_fn(spec))
        .replace("__LAUNCHPAD_IDENTITY_GATED_FN__", "identity_turn_gated")
        .replace("__LAUNCHPAD_TOOLKIT_TOOLS__", toolkit_tools)
        .replace(
            "__LAUNCHPAD_TOOLKIT_TOOL_DESCRIPTIONS__",
            repr({
                **toolkit_tool_descriptions(list(spec.toolkits)),
                **builder_tool_descriptions(spec),
            }),
        )
        .replace(
            "__LAUNCHPAD_TOOL_DESCRIPTION_OVERRIDES__",
            repr(spec.tool_description_overrides),
        )
    )


def base_requirements() -> list[str]:
    lines = (TEMPLATE_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]
