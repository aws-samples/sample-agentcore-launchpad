"""Delegation (GLOSSARY.md; ADR-0001, ADR-0002): an agent finds Specialists in the
Registry at question time and hands a question to one of them.

``allow`` is the optional Delegation allow-list. The member sends agent ids only;
``kind`` / ``arn`` are server-owned, filled by ``services.delegation.resolve_allow`` on
save and again by the deploy's generate stage, so a client-sent ARN never reaches an IAM
grant."""

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.strands_builder import _AGENT_ID_RE

DELEGATION_METHODS = ("zip_runtime", "container")
# the two tools a delegating agent gets; no other tool of that agent may take a name
# (``strands_builder._check_sb2`` / ``_check_sb3`` for agent and custom tools)
DELEGATION_TOOL_NAMES = ("discover_agents", "call_agent")
# the in-process SDK MCP server carrying them in the container template; a delegating
# container's own MCP servers may not take its name (they share one mcp_servers dict)
DELEGATION_MCP_SERVER = "launchpad_delegation"
MAX_DELEGATION_ALLOW = 20
# an exact runtime or harness ARN — no wildcard, no endpoint suffix (house style:
# ``schemas.strands_builder._RUNTIME_ARN_RE``); ``agent_iam`` re-checks it per kind
_DELEGATION_ARN_RE = (
    r"^arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:\d{12}:(runtime|harness)/[A-Za-z0-9_-]{1,100}$"
)


class DelegationAllow(BaseModel):
    agent_id: str = Field(pattern=_AGENT_ID_RE)
    # ── server-owned ──
    kind: Literal["runtime", "harness"] | None = None
    arn: str | None = Field(default=None, max_length=2048, pattern=_DELEGATION_ARN_RE)


class Delegation(BaseModel):
    allow: list[DelegationAllow] = Field(default_factory=list, max_length=MAX_DELEGATION_ALLOW)

    @model_validator(mode="after")
    def _unique(self) -> "Delegation":
        ids = [a.agent_id for a in self.allow]
        if len(ids) != len(set(ids)):
            raise ValueError("delegation.allow agent ids must be unique")
        return self


def check_delegation(spec: Any) -> None:
    """Where ``delegation`` may sit. ``spec`` is the ``AgentSpec`` (typed loosely)."""
    if spec.delegation is None:
        return
    if spec.method not in DELEGATION_METHODS:
        raise ValueError("Delegation applies to the zip_runtime and container methods only in v1")
    if spec.protocol != "http":
        raise ValueError(
            "Delegation needs protocol=http — the hop counter travels only in the "
            "platform payload, so an A2A or MCP server could loop unbounded (ADR-0001)"
        )
    if spec.code or spec.code_bundle:
        raise ValueError(
            "Delegation cannot be combined with code/code_bundle — those specs deploy "
            "their own source and never render the platform template"
        )
    # a rest tool is registered under its name with "-" → "_" (identity_tools.py.tmpl);
    # a remote MCP server's tool names are only known at runtime
    for ref in spec.tools:
        if ref.type == "rest" and ref.name.replace("-", "_") in DELEGATION_TOOL_NAMES:
            raise ValueError(
                f"tool name {ref.name!r} is taken by delegation "
                f"({', '.join(DELEGATION_TOOL_NAMES)}) — rename it"
            )
    if spec.method == "container":
        _check_container_servers(spec)


def _check_container_servers(spec: Any) -> None:
    """Registry MCP chips and the free-text LAUNCHPAD_MCP_SERVERS keys (parsed as
    tolerantly as the renderer does) must leave the delegation server's name free."""
    try:
        free = json.loads(spec.env.get("LAUNCHPAD_MCP_SERVERS", "") or "{}")
    except ValueError:
        free = {}
    names = set(free) if isinstance(free, dict) else set()
    names |= {ref.name for ref in spec.tools if ref.type == "mcp"}
    if DELEGATION_MCP_SERVER in names:
        raise ValueError(
            f"MCP server name {DELEGATION_MCP_SERVER!r} is taken by delegation — rename it"
        )
