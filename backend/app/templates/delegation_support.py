"""Renders the Delegation source (GLOSSARY.md; ADR-0002), shared by the Strands and
Claude Agent SDK templates, and the system-prompt section both append — the platform
only explains the two tools; when to delegate is the agent's own prompt.

``delegation_support.py.tmpl`` needs the shared call core (``agent_call_support``)
above it: the Strands template gets the core from SB-2, which a delegating spec always
renders; a host without it asks ``render_delegation_support(with_call_core=True)``.
"""

from pathlib import Path

from app.schemas.agent import AgentSpec
from app.schemas.delegation import DELEGATION_TOOL_NAMES
from app.templates.agent_call_support import render_call_core

DELEGATION_TEMPLATE = Path(__file__).with_name("delegation_support.py.tmpl")
DELEGATION_PROMPT_SECTION = (
    "\n\nYou can delegate to other agents. Call discover_agents with a short topical "
    "query to find specialists, then call_agent with the exact name of one of them, the "
    "complete question and one sentence on why you chose it. Delegate only what your own "
    "tools cannot answer. If no specialist fits, say so instead of guessing."
)


__all__ = [
    "DELEGATION_PROMPT_SECTION", "DELEGATION_TOOL_NAMES", "delegation_prompt_section",
    "render_delegation_support", "uses_delegation",
]


def uses_delegation(spec: AgentSpec) -> bool:
    return spec.delegation is not None


def delegation_literal(spec: AgentSpec) -> dict[str, list[str]]:
    """The DELEGATION literal: the allow-list's agent ids (empty = every discoverable
    card). The resolved ARNs are not baked — they only shape the IAM grant."""
    if spec.delegation is None:
        return {}
    return {"allow": [a.agent_id for a in spec.delegation.allow]}


def render_delegation_support(spec: AgentSpec, *, with_call_core: bool) -> str:
    """The support block; ``with_call_core`` prepends the core when nothing else
    (SB-2 in the Strands template) already rendered it."""
    source = DELEGATION_TEMPLATE.read_text(encoding="utf-8").replace(
        "__LAUNCHPAD_DELEGATION__", repr(delegation_literal(spec))
    )
    if with_call_core:
        source = render_call_core(spec.timeout_seconds).rstrip("\n") + "\n\n\n" + source
    return source.rstrip("\n")


def delegation_prompt_section(spec: AgentSpec) -> str:
    return DELEGATION_PROMPT_SECTION if uses_delegation(spec) else ""
