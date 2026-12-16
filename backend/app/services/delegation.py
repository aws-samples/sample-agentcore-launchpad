"""Delegation (GLOSSARY.md; ADR-0002): the server-owned facts of a spec's allow-list.

``resolve_allow`` runs on save (``routers/agents.py``, strict: 404 / 422) and again in
the deploy's generate stage (``resolve_for_deploy``, lenient: a deleted agent is
dropped with a log line). Only agents of the current project resolve: the session's
project criteria hide every other project's row (Agent is not a shareable model), and
``resolve_allow`` re-checks ``project_id`` explicitly. Discovery is project-scoped, so
an allow-listed agent of another project could never be offered anyway. The deploy
worker has no current project, so ``resolve_for_deploy`` binds the delegator's own."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.core.config import get_settings
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.schemas.delegation import Delegation, DelegationAllow
from app.services import invoke_access

_MESSAGES = {
    "workshop": "the workshop requires a project check on each Launchpad invocation",
    "not_deployed": "it is not deployed",
    "not_agent": "only AgentCore Runtime and Harness agents can be delegated to",
    "protocol": "an MCP server is a tool server, not an agent",
    "jwt_inbound": "it accepts JWT bearer tokens only, and the delegating agent signs with IAM",
}


def eligibility(row: Agent) -> str | None:
    """Why ``row`` cannot be a Specialist (a reason code), or None."""
    if (row.spec or {}).get("refund_workshop"):
        return "workshop"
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


def not_found(agent_id: str) -> NotFoundError:
    """The one 404 an allow-listed id the caller may not use answers (missing, hidden,
    deleted, another workspace's or another project's all read the same)."""
    return NotFoundError("delegation.not_found", f"agent {agent_id!r} not found",
                         {"agent_id": agent_id})


def _in_current_project(row: Agent) -> bool:
    """Explicit, on top of the session's project criteria: a delegator resolved with
    no current project (a legacy agent with ``project_id`` NULL, deployed under
    ``project_context(None)``) must not reach another project's agent."""
    owner = getattr(row, "project_id", None)
    return owner is None or owner == current_project()


# lenient (a stored id): a missing id is dropped, and so are these reasons; any other is
# transient (a deploy in flight, a failed one, an inbound-auth switch): ledger facts are kept
_DROP_REASONS = frozenset({"not_agent", "workshop"})


def _ineligible(row: Agent, reason: str) -> AppError:
    return AppError(f"delegation.{reason}",
                    f"agent {row.name!r} cannot be delegated to: {_MESSAGES[reason]}",
                    {"agent_id": row.id, "reason": reason}, status_code=422)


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

    Strict (a newly added id on save): 404 for an id the current project cannot see,
    422 for an ineligible one. Lenient (every id on deploy — ``drop_ineligible`` — and
    a redeploy's already-stored ids — ``lenient_ids``): a missing or non-agent id is
    dropped (logged when ``log`` is given — the deploy stage passes one, a redeploy
    save does not); a row that still has an ARN but is transiently ineligible
    is kept with its ledger facts, so a deploy in flight never edits the member's list.
    Self-reference always raises, and so does a non-empty list that dropping empties:
    an empty allow-list means every discoverable card, so emptying must fail closed."""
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
                   or bool(workspace_id and row.workspace_id != workspace_id)
                   or not _in_current_project(row))
        lenient = drop_ineligible or ref.agent_id in lenient_ids
        if missing:
            if not lenient:
                raise not_found(ref.agent_id)
            if log:
                log(f"delegation: allow-listed agent {ref.agent_id} dropped (missing)")
            continue
        reason = eligibility(row)
        if reason is None:
            out.append(_ref(row))
            continue
        if not lenient:
            raise _ineligible(row, reason)
        if reason in _DROP_REASONS or not row.arn:
            if log:
                log(f"delegation: allow-listed agent {ref.agent_id} dropped ({reason})")
            continue
        if log:
            log(f"delegation: allow-listed agent {ref.agent_id} kept ({reason})")
        out.append(_ref(row))
    if spec.delegation.allow and not out:
        raise AppError(
            "delegation.allow_emptied",
            "every agent on this agent's delegation allow-list is gone or ineligible — "
            "edit the allow-list (an empty list would mean any agent)",
            status_code=422,
        )
    return out


def _ref(row: Agent) -> dict[str, Any]:
    return {"agent_id": row.id, "kind": invoke_access.resource_kind(row), "arn": row.arn}


def resolved_spec(db: Session, spec: AgentSpec, **kw: Any) -> AgentSpec:
    """``spec`` with its allow-list resolved (the same object without Delegation).
    A copy, not a rebuild, so private attributes (a deploy-time
    ``ContextLayerRef._gateway_url``) survive."""
    if spec.delegation is None:
        return spec
    return _with_allow(spec, resolve_allow(db, spec, **kw))


def _with_allow(spec: AgentSpec, allow: list[dict[str, Any]]) -> AgentSpec:
    return spec.model_copy(update={
        "delegation": Delegation(allow=[DelegationAllow(**a) for a in allow]),
    })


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


def resolve_for_deploy(agent: Agent, spec: AgentSpec, log: Callable[[str], None]) -> AgentSpec:
    """The deploy's generate stage (zip_runtime and container): refuse Delegation under
    the shared execution role, re-read the allow-list leniently under the agent's own
    project (the worker has none current), and store it on the row, so the provision
    stage grants exactly the resolved Specialists. Every refusal — including an
    allow-list the re-read would empty — surfaces as ``RuntimeError`` so the job fails
    readably, and nothing is written back then."""
    if spec.delegation is None:
        return spec
    db = object_session(agent)
    if db is None:
        raise RuntimeError("agent row is detached — cannot resolve its delegation allow-list")
    try:
        refuse_shared_role(spec)
        with project_context(agent.project_id):
            allow = resolve_allow(
                db, spec, agent_id=agent.id, workspace_id=agent.workspace_id,
                drop_ineligible=True, log=log,
            )
    except AppError as err:
        raise RuntimeError(str(err)) from err
    if {"allow": allow} != (agent.spec or {}).get("delegation"):
        # the pipeline commits with the stage's status, before provision reads the row
        agent.spec = {**(agent.spec or {}), "delegation": {"allow": allow}}
    return _with_allow(spec, allow)
