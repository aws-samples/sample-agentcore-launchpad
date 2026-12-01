"""Delegation (GLOSSARY.md; ADR-0002): the server-owned facts of a spec's allow-list.

``resolve_allow`` runs on save (``routers/agents.py``, strict: 404 / 422) and again in
the deploy's generate stage (``deployer/zip_runtime.resolve_delegation``, lenient: a
deleted or now-ineligible agent is dropped with a log line). Only agents of the current
project resolve: the session's project criteria hide every other project's row (Agent
is not a shareable model), and discovery is project-scoped, so an allow-listed agent of
another project could never be offered anyway. The deploy worker has no current
project, so its caller binds the delegating agent's own."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError, NotFoundError
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import invoke_access

_MESSAGES = {
    "not_deployed": "it is not deployed",
    "not_agent": "only AgentCore Runtime and Harness agents can be delegated to",
    "protocol": "an MCP server is a tool server, not an agent",
    "jwt_inbound": "it accepts JWT bearer tokens only, and the delegating agent signs with IAM",
}


def eligibility(row: Agent) -> str | None:
    """Why ``row`` cannot be a Specialist (a reason code), or None."""
    kind = invoke_access.resource_kind(row)
    if kind not in ("runtime", "harness"):
        return "not_agent"
    if row.status != "active" or not row.arn:
        return "not_deployed"
    if kind == "runtime" and ((row.spec or {}).get("protocol") or "http") not in ("http", "a2a"):
        return "protocol"
    if invoke_access.mode_of(row) == "jwt":
        return "jwt_inbound"
    return None


def resolve_allow(
    db: Session,
    spec: AgentSpec,
    *,
    agent_id: str | None,
    workspace_id: str | None,
    drop_ineligible: bool = False,
    lenient_ids: frozenset[str] = frozenset(),
    log: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """The spec's allow-list as stored-spec dicts, ``kind`` / ``arn`` read from the
    ledger (a client-sent value never survives).

    Strict (save): 404 for an id the current project cannot see, 422 for an ineligible
    or self-referencing one. ``drop_ineligible`` (deploy): a missing or ineligible id
    is dropped and logged instead; self-reference still raises. ``lenient_ids`` (a
    redeploy's already-stored ids) are dropped that way even on a strict save, so an
    agent that became ineligible since never blocks a re-publish."""
    if spec.delegation is None:
        return []
    out: list[dict[str, Any]] = []
    for ref in spec.delegation.allow:
        if agent_id and ref.agent_id == agent_id:
            raise AppError("delegation.self", "an agent cannot delegate to itself",
                           {"agent_id": ref.agent_id}, status_code=422)
        # the session is project-scoped: another project's agent reads as missing
        row = db.execute(select(Agent).where(Agent.id == ref.agent_id)).scalar_one_or_none()
        missing = (row is None or row.status == "deleted"
                   or bool(workspace_id and row.workspace_id != workspace_id))
        reason = "missing" if missing else eligibility(row)
        if reason is None:
            out.append({"agent_id": row.id, "kind": invoke_access.resource_kind(row),
                        "arn": row.arn})
            continue
        if drop_ineligible or ref.agent_id in lenient_ids:
            if log:
                log(f"delegation: allow-listed agent {ref.agent_id} dropped ({reason})")
            continue
        if reason == "missing":
            raise NotFoundError("delegation.not_found", f"agent {ref.agent_id!r} not found",
                                {"agent_id": ref.agent_id})
        raise AppError(f"delegation.{reason}",
                       f"agent {row.name!r} cannot be delegated to: {_MESSAGES[reason]}",
                       {"agent_id": row.id, "reason": reason}, status_code=422)
    return out


def resolved_spec(db: Session, spec: AgentSpec, **kw: Any) -> AgentSpec:
    """``spec`` with its allow-list resolved (the same object without Delegation)."""
    if spec.delegation is None:
        return spec
    allow = resolve_allow(db, spec, **kw)
    return AgentSpec(**{**spec.model_dump(), "delegation": {"allow": allow}})


def refuse_shared_role(spec: AgentSpec) -> None:
    """422 for Delegation under the shared execution role (Q12): it has no Registry
    grant, and adding one would widen every agent."""
    if spec.delegation is not None and not get_settings().per_agent_execution_roles:
        raise AppError(
            "delegation.shared_role",
            "Delegation needs per-agent execution roles — the shared role has no Registry "
            "grant, and adding one would widen every agent",
            status_code=422,
        )
