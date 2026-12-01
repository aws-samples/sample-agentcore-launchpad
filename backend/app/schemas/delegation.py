"""Delegation (GLOSSARY.md; ADR-0001, ADR-0002): an agent finds Specialists in the
Registry at question time and hands a question to one of them.

``allow`` is the optional Delegation allow-list. The member sends agent ids only;
``kind`` / ``arn`` are server-owned, filled by ``services.delegation.resolve_allow`` on
save and again by the deploy's generate stage, so a client-sent ARN never reaches an IAM
grant."""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.strands_builder import _AGENT_ID_RE

DELEGATION_METHODS = ("zip_runtime", "container")
MAX_DELEGATION_ALLOW = 20


class DelegationAllow(BaseModel):
    agent_id: str = Field(pattern=_AGENT_ID_RE)
    # ── server-owned ──
    kind: Literal["runtime", "harness"] | None = None
    arn: str | None = Field(default=None, max_length=2048)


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
